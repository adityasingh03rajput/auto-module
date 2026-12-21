"""Nus Companion response pipeline port.

Mirrors companion/src/llm.js: a single streaming interface over OpenAI,
Anthropic and Gemini, with the same request shaping, image handling, prompt
caching (Anthropic), thinking budget (Gemini Flash) and publik/envClaude
selection rules. Used by the desktop bridge so the Perchance controller can
opt into multi-provider LLM replies without exposing keys in the browser.
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

DEBUG = False


def _key_bases():
    bases = []
    try:
        from .persist import state_path
        bases.append(os.path.dirname(state_path()))
    except Exception:
        pass
    bases.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return bases


def _dotenv_get(name):
    for b in _key_bases():
        try:
            with open(os.path.join(b, ".env"), "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    if k.strip() == name:
                        v = v.strip().strip('"').strip("'")
                        if v:
                            return v
        except Exception:
            continue
    return ""


def _env(name):
    v = (os.environ.get(name) or "").strip()
    if not v:
        v = _dotenv_get(name)
    return v


def _strip_data_url(data_url):
    m = re.match(r"^data:(.+?);base64,(.*)$", data_url or "", re.S)
    if not m:
        return None
    return {"mime": m.group(1), "b64": m.group(2)}


def _sse_lines(resp):
    for raw in resp:
        try:
            line = raw.decode("utf-8", "replace")
        except Exception:
            continue
        yield line.rstrip("\r\n")


def _http_post(url, headers, payload, timeout=120):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    return urllib.request.urlopen(req, timeout=timeout)


# ---------------------------------------------------------------- OpenAI ---
def stream_openai(api_key, model, system, turns, image_data_url=None,
                  max_tokens=4096, on_token=None, base_url=None, signal=None,
                  **_):
    if on_token is None:
        on_token = lambda t: None
    messages = [{"role": "system", "content": system}]
    for i, t in enumerate(turns or []):
        last = (i == len(turns) - 1)
        if last and image_data_url and t.get("role") == "user":
            messages.append({"role": "user", "content": [
                {"type": "text", "text": t.get("text", "")},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]})
        else:
            messages.append({"role": t.get("role", "user"), "content": t.get("text", "")})
    url_base = (base_url or "https://api.openai.com/v1").rstrip("/")
    if not url_base.endswith("/chat/completions") and not url_base.endswith("/completions"):
        url = url_base + "/chat/completions"
    else:
        url = url_base
    payload = {"model": model, "messages": messages, "stream": True,
               "max_tokens": max_tokens}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    full = ""
    try:
        resp = _http_post(url, headers, payload)
        for line in _sse_lines(resp):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            if not data:
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = (choices[0].get("delta") or {}).get("content")
            if delta:
                full += delta
                try:
                    on_token(delta)
                except Exception:
                    pass
        try:
            resp.close()
        except Exception:
            pass
    except Exception as e:
        if DEBUG:
            print("[DEBUG LLM] streamOpenAI error:", e)
        raise
    if DEBUG:
        print("[DEBUG LLM] streamOpenAI finished, length:", len(full))
    return full


# -------------------------------------------------------------- Anthropic ---
def stream_anthropic(api_key, model, system, turns, image_data_url=None,
                     max_tokens=4096, on_token=None, effort=None, signal=None,
                     on_usage=None, assignment=False, **_):
    if on_token is None:
        on_token = lambda t: None
    messages = []
    for i, t in enumerate(turns or []):
        last = (i == len(turns) - 1)
        if last and image_data_url and t.get("role") == "user":
            img = _strip_data_url(image_data_url)
            content = []
            if img:
                content.append({"type": "image", "source": {"type": "base64",
                                "media_type": img["mime"], "data": img["b64"]}})
            content.append({"type": "text", "text": t.get("text", "")})
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": t.get("role", "user"), "content": t.get("text", "")})
    cached_system = ([{"type": "text", "text": str(system),
                      "cache_control": {"type": "ephemeral"}}]
                     if system else None)
    mt = (int(max_tokens) if assignment else max(int(max_tokens or 0), 4096)) if max_tokens else 4096
    if not mt:
        mt = 4096
    payload = {"model": model, "max_tokens": mt, "system": cached_system,
               "messages": messages, "stream": True}
    if effort and not re.search(r"haiku", str(model), re.I):
        payload["output_config"] = {"effort": str(effort)}
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key or "",
        "anthropic-version": "2023-06-01",
    }
    full = ""
    usage = {}
    stop_reason = ""
    try:
        resp = _http_post(url, headers, payload)
        event_type = ""
        for line in _sse_lines(resp):
            if line.startswith("event:"):
                event_type = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            if event_type == "message_start":
                usage = dict(usage, **(obj.get("message", {}).get("usage") or {}))
            elif event_type == "message_delta":
                usage = dict(usage, **(obj.get("usage") or {}))
                stop_reason = (obj.get("delta") or {}).get("stop_reason") or stop_reason
                if on_usage and usage.get("input_tokens") is not None and usage.get("output_tokens") is not None:
                    try:
                        on_usage(usage)
                    except Exception:
                        pass
            elif event_type == "content_block_delta":
                d = obj.get("delta") or {}
                if d.get("type") == "text_delta":
                    txt = d.get("text") or ""
                    full += txt
                    try:
                        on_token(txt)
                    except Exception:
                        pass
        try:
            resp.close()
        except Exception:
            pass
    except Exception as e:
        if DEBUG:
            print("[DEBUG LLM] streamAnthropic error:", e)
        raise
    if assignment and stop_reason and stop_reason != "end_turn":
        raise RuntimeError("incomplete model reply: " + stop_reason)
    if DEBUG:
        print("[DEBUG LLM] streamAnthropic finished, length:", len(full))
    return full


# ------------------------------------------------------------------ Gemini ---
def _gemini_contents(turns, image_data_url):
    contents = []
    for i, t in enumerate(turns or []):
        last = (i == len(turns) - 1)
        parts = [{"text": t.get("text", "")}]
        if last and image_data_url and t.get("role") == "user":
            img = _strip_data_url(image_data_url)
            if img:
                parts.append({"inlineData": {"mimeType": img["mime"], "data": img["b64"]}})
        contents.append({"role": "model" if t.get("role") == "assistant" else "user",
                        "parts": parts})
    return contents


def stream_gemini(api_key, model, system, turns, image_data_url=None,
                  max_tokens=4096, on_token=None, signal=None, json=False,
                  on_usage=None, assignment=False, **_):
    if on_token is None:
        on_token = lambda t: None
    contents = _gemini_contents(turns, image_data_url)
    config = {"systemInstruction": system}
    if max_tokens:
        config["maxOutputTokens"] = max(int(max_tokens or 0), 1024)
    if json:
        config["responseMimeType"] = "application/json"
    if not assignment and re.search(r"flash", str(model), re.I):
        config["thinkingConfig"] = {"thinkingBudget": 0}
    payload = {"contents": contents, "generationConfig": config}
    # move systemInstruction out of generationConfig to top-level as Nus does
    payload["systemInstruction"] = {"parts": [{"text": system}]} if isinstance(system, str) else system
    # Actually Nus passes systemInstruction: system (string) in config; REST wants object.
    # Keep both: top-level systemInstruction object, generationConfig without it.
    config.pop("systemInstruction", None)
    payload["generationConfig"] = config
    url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:streamGenerateContent"
           "?alt=sse&key=%s" % (urllib.parse.quote(str(model), safe=""), urllib.parse.quote(str(api_key), safe="")))
    headers = {"Content-Type": "application/json"}
    full = ""
    last_finish = "UNKNOWN"
    usage = None
    try:
        resp = _http_post(url, headers, payload)
        for line in _sse_lines(resp):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            cands = obj.get("candidates") or []
            if cands and cands[0].get("finishReason"):
                last_finish = cands[0]["finishReason"]
            # text extraction
            txt = None
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                if parts and "text" in parts[0]:
                    txt = parts[0].get("text")
            if txt is None and isinstance(obj.get("text"), str):
                txt = obj.get("text")
            if txt:
                full += txt
                try:
                    on_token(txt)
                except Exception:
                    pass
            um = obj.get("usageMetadata")
            if (um and isinstance(um.get("promptTokenCount"), (int, float))
                    and isinstance(um.get("candidatesTokenCount"), (int, float))):
                usage = {"input_tokens": um["promptTokenCount"],
                        "output_tokens": um["candidatesTokenCount"]}
        try:
            resp.close()
        except Exception:
            pass
    except Exception as e:
        if DEBUG:
            print("[DEBUG LLM] streamGemini error:", e)
        raise
    if usage and on_usage:
        try:
            on_usage(usage)
        except Exception:
            pass
    if assignment and last_finish and not re.match(r"^(STOP|UNKNOWN)$", last_finish):
        raise RuntimeError("incomplete model reply: " + last_finish)
    if DEBUG:
        print("[DEBUG LLM] streamGemini finished, length:", len(full))
    return full


def complete_gemini(api_key, model, system, turns, image_data_url=None,
                    max_tokens=512, json=False, on_delta=None, signal=None, **_):
    if on_delta is None:
        on_delta = lambda t: None
    contents = _gemini_contents(turns, image_data_url)
    config = {"systemInstruction": {"parts": [{"text": system}]},
              "maxOutputTokens": max(int(max_tokens or 0), 1024),
              "temperature": 0.2}
    if re.search(r"flash", str(model), re.I):
        config["thinkingConfig"] = {"thinkingBudget": 0}
    if json:
        config["responseMimeType"] = "application/json"
    payload = {"contents": contents, "generationConfig": config}
    url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
           "?key=%s" % (urllib.parse.quote(str(model), safe=""), urllib.parse.quote(str(api_key), safe="")))
    # streaming path when on_delta provided and not json
    if callable(on_delta) and not json:
        surl = ("https://generativelanguage.googleapis.com/v1beta/models/%s:streamGenerateContent"
                "?alt=sse&key=%s" % (urllib.parse.quote(str(model), safe=""), urllib.parse.quote(str(api_key), safe="")))
        full = ""
        try:
            resp = _http_post(surl, {"Content-Type": "application/json"},
                              {"contents": contents, "generationConfig": config})
            for line in _sse_lines(resp):
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                cands = obj.get("candidates") or []
                txt = None
                if cands:
                    parts = (cands[0].get("content") or {}).get("parts") or []
                    if parts and "text" in parts[0]:
                        txt = parts[0].get("text")
                if txt:
                    full += txt
                    try:
                        on_delta(txt)
                    except Exception:
                        pass
            try:
                resp.close()
            except Exception:
                pass
        except Exception as e:
            if DEBUG:
                print("[DEBUG LLM] completeGemini stream error:", e)
            raise
        return full
    # non-streaming
    try:
        resp = _http_post(url, {"Content-Type": "application/json"}, payload)
        raw = resp.read().decode("utf-8", "replace")
        try:
            resp.close()
        except Exception:
            pass
        obj = json.loads(raw)
        # extract text
        cands = obj.get("candidates") or []
        if cands:
            parts = (cands[0].get("content") or {}).get("parts") or []
            if parts and "text" in parts[0]:
                return parts[0].get("text") or ""
        if isinstance(obj.get("text"), str):
            return obj.get("text")
        return ""
    except Exception as e:
        if DEBUG:
            print("[DEBUG LLM] completeGemini error:", e)
        raise


# ---------------------------------------------------------------- publik ---
publik = None
try:
    import importlib
    publik = importlib.import_module(".publik", package=__package__)
except Exception:
    try:
        publik = importlib.import_module("publik")
    except Exception:
        publik = None


def publik_active():
    if publik is None:
        return False
    try:
        return bool(publik.active())
    except Exception:
        return False


def publik_provider():
    if publik is None:
        return None
    try:
        return publik.provider()
    except Exception:
        return None


def publik_model(tier, model_override=None):
    if publik is None:
        return None
    try:
        return publik.model(tier, model_override) if model_override is not None else publik.model(tier)
    except Exception:
        try:
            return publik.model(tier)
        except Exception:
            return None


def publik_prepare_image(data_url):
    if publik is None:
        return data_url
    try:
        return publik.prepareImage(data_url)
    except Exception:
        try:
            return publik.prepare_image(data_url)
        except Exception:
            return data_url


def publik_llm_factory(settings):
    p = publik_provider()
    if p is None:
        return None
    def tier_of(s):
        return "smart" if (s and s.get("smart")) else "fast"

    def run(args):
        img = args.get("imageDataUrl")
        if img:
            img = publik_prepare_image(img)
        return stream_openai(api_key=p.get("apiKey") if isinstance(p, dict) else getattr(p, "apiKey", ""),
                            model=args.get("model"),
                            system=args.get("system"),
                            turns=args.get("turns"),
                            image_data_url=img,
                            max_tokens=args.get("maxTokens", 4096),
                            on_token=args.get("onToken"),
                            base_url=p.get("baseURL") if isinstance(p, dict) else getattr(p, "baseURL", None))

    class L:
        pass
    llm = {
        "provider": "publik",
        "model": None,
        "apiKey": p.get("apiKey") if isinstance(p, dict) else getattr(p, "apiKey", ""),
        "ready": True,
        "maxTokens": 4096,
    }
    model = publik_model(tier_of(settings))
    llm["model"] = model

    def stream(params):
        args = {"apiKey": llm["apiKey"], "model": model, "maxTokens": 4096}
        args.update(params or {})
        args["model"] = model
        return run({"maxTokens": 4096, **(params or {}), "model": model,
                   "onToken": (params or {}).get("onToken")})

    def complete(params):
        params = params or {}
        m = publik_model(tier_of(settings), params.get("model"))
        args = {"maxTokens": params.get("maxTokens") or 512, **params,
                "model": m or model,
                "onToken": params.get("onToken") or params.get("onDelta") or (lambda t: None)}
        return run({"maxTokens": args["maxTokens"], **{k: v for k, v in args.items()
                   if k not in ("maxTokens",)}, "onToken": args["onToken"]})

    llm["stream"] = stream
    llm["complete"] = complete
    return llm


# -------------------------------------------------------------- createLLM ---
def create_llm(settings):
    settings = settings or {}
    env_claude = (os.environ.get("NUS_COMPANION_CLAUDE_API") == "1"
                  and bool(os.environ.get("ANTHROPIC_API_KEY")))
    if not env_claude and publik is not None and publik_active():
        llm = publik_llm_factory(settings)
        if llm is not None:
            return llm
    provider = "anthropic" if env_claude else (settings.get("provider") or "")
    keys = settings.get("apiKeys") or {}
    urls = settings.get("apiUrls") or {}
    base_url = urls.get(provider) if isinstance(urls, dict) else None
    api_key = (os.environ.get("ANTHROPIC_API_KEY") if env_claude
               else keys.get(provider))
    tier = "smart" if settings.get("smart") else "fast"
    if env_claude:
        model = os.environ.get("NUS_COMPANION_CLAUDE_MODEL") or "claude-sonnet-5"
    else:
        models = settings.get("models") or {}
        model = (models.get(provider) or {}).get(tier)
    max_tokens = 4096

    if DEBUG:
        print("[DEBUG LLM] createLLM initialized:", {"provider": provider,
              "model": model, "isKeyPresent": bool(api_key), "ready": bool(api_key and model)})

    def stream(params):
        params = params or {}
        args = {"apiKey": api_key, "model": model, "maxTokens": max_tokens}
        args.update(params)
        args["apiKey"] = api_key
        args["model"] = model
        args["maxTokens"] = max_tokens
        if "baseURL" not in args or not args.get("baseURL"):
            args["baseURL"] = base_url
        # pass through extra keys
        for k in ("system", "turns", "imageDataUrl", "onToken", "signal",
                  "json", "effort", "onUsage", "assignment", "baseURL"):
            if k in params:
                args[k] = params[k]
        if provider == "openai":
            return stream_openai(api_key=args.get("apiKey"), model=args.get("model"),
                                system=args.get("system"), turns=args.get("turns"),
                                image_data_url=args.get("imageDataUrl"),
                                max_tokens=args.get("maxTokens"),
                                on_token=args.get("onToken"), base_url=args.get("baseURL"),
                                signal=args.get("signal"))
        if provider == "nvidia":
            return stream_openai(api_key=args.get("apiKey"), model=args.get("model"),
                                system=args.get("system"), turns=args.get("turns"),
                                image_data_url=args.get("imageDataUrl"),
                                max_tokens=args.get("maxTokens"),
                                on_token=args.get("onToken"),
                                base_url="https://integrate.api.nvidia.com/v1",
                                signal=args.get("signal"))
        if provider == "anthropic":
            return stream_anthropic(api_key=args.get("apiKey"), model=args.get("model"),
                                   system=args.get("system"), turns=args.get("turns"),
                                   image_data_url=args.get("imageDataUrl"),
                                   max_tokens=args.get("maxTokens"),
                                   on_token=args.get("onToken") or (lambda t: None),
                                   effort=args.get("effort"),
                                   signal=args.get("signal"),
                                   on_usage=args.get("onUsage"),
                                   assignment=args.get("assignment", False))
        if provider == "gemini":
            return stream_gemini(api_key=args.get("apiKey"), model=args.get("model"),
                                system=args.get("system"), turns=args.get("turns"),
                                image_data_url=args.get("imageDataUrl"),
                                max_tokens=args.get("maxTokens"),
                                on_token=args.get("onToken") or (lambda t: None),
                                signal=args.get("signal"),
                                json=args.get("json", False),
                                on_usage=args.get("onUsage"),
                                assignment=args.get("assignment", False))
        if provider == "perchance":
            raise RuntimeError("perchance controller path: use license override")
        raise ValueError("unknown provider: " + str(provider))

    def complete(params):
        params = params or {}
        args = {"apiKey": api_key, "model": (params.get("model") or model),
                "maxTokens": (params.get("maxTokens") or 512)}
        # carry system/turns/image etc from params
        system_v = params.get("system")
        turns_v = params.get("turns")
        image_v = params.get("imageDataUrl")
        on_token_v = params.get("onToken") or params.get("onDelta") or (lambda t: None)
        json_v = params.get("json", False)
        effort_v = params.get("effort")
        signal_v = params.get("signal")
        m = args["model"]
        if provider == "gemini":
            return complete_gemini(api_key=api_key, model=m, system=system_v,
                                  turns=turns_v, image_data_url=image_v,
                                  max_tokens=args["maxTokens"], json=json_v,
                                  on_delta=on_token_v, signal=signal_v)
        if provider == "openai":
            return stream_openai(api_key=api_key, model=m, system=system_v,
                                turns=turns_v, image_data_url=image_v,
                                max_tokens=args["maxTokens"], on_token=on_token_v,
                                base_url=base_url, signal=signal_v)
        if provider == "nvidia":
            return stream_openai(api_key=api_key, model=m, system=system_v,
                                turns=turns_v, image_data_url=image_v,
                                max_tokens=args["maxTokens"], on_token=on_token_v,
                                base_url=base_url or "https://integrate.api.nvidia.com/v1",
                                signal=signal_v)
        if provider == "anthropic":
            return stream_anthropic(api_key=api_key, model=m, system=system_v,
                                  turns=turns_v, image_data_url=image_v,
                                  max_tokens=args["maxTokens"], on_token=on_token_v,
                                  effort=effort_v, signal=signal_v)
        if provider == "perchance":
            raise RuntimeError("perchance controller path: use license override")
        raise ValueError("unknown provider: " + str(provider))

    return {
        "provider": provider,
        "model": model,
        "apiKey": api_key,
        "ready": (True if provider == "perchance" else bool(api_key and model)),
        "maxTokens": max_tokens,
        "stream": stream,
        "complete": complete,
    }


def load_settings():
    """Build a Nus-style settings dict from env/.env."""
    def g(n):
        return _env(n)
    models = {
        "openai": {"fast": g("OPENAI_MODEL") or "gpt-4o-mini",
                   "smart": g("OPENAI_MODEL_SMART") or "gpt-4o"},
        "nvidia": {"fast": g("NVIDIA_MODEL") or "meta/llama-3.1-8b-instruct",
                   "smart": g("NVIDIA_MODEL_SMART") or "meta/llama-3.1-70b-instruct"},
        "anthropic": {"fast": g("ANTHROPIC_MODEL") or "claude-3-5-haiku-latest",
                      "smart": g("ANTHROPIC_MODEL_SMART") or "claude-3-5-sonnet-latest"},
        "gemini": {"fast": g("GEMINI_MODEL") or "gemini-2.0-flash",
                   "smart": g("GEMINI_MODEL_SMART") or "gemini-1.5-pro"},
    }
    lic_key = os.environ.get("SCREENAGENT_LICENSE_KEY") or g("SCREENAGENT_LICENSE_KEY")
    override = (os.environ.get("SCREENAGENT_LICENSE_OVERRIDE") or g("SCREENAGENT_LICENSE_OVERRIDE") or "").strip() == "1"
    api_keys = {
        "openai": g("OPENAI_API_KEY"),
        "nvidia": g("NVIDIA_API_KEY") or g("OPENAI_API_KEY"),
        "anthropic": g("ANTHROPIC_API_KEY"),
        "gemini": g("GEMINI_API_KEY"),
        "perchance": lic_key if (override or lic_key) else "",
    }
    def _default_base(p, key):
        if p == "openai":
            u = g("OPENAI_API_URL")
            if u:
                return u
            if str(key or "").startswith("sk-or-"):
                return "https://openrouter.ai/api/v1"
            return "https://api.openai.com/v1"
        if p == "nvidia":
            return g("NVIDIA_API_URL") or "https://integrate.api.nvidia.com/v1"
        if p == "anthropic":
            return g("ANTHROPIC_API_URL") or "https://api.anthropic.com"
        if p == "perchance":
            return ""
        return g("GEMINI_API_URL") or ""
    api_urls = {p: _default_base(p, api_keys.get(p)) for p in api_keys}
    provider = g("AI_PROVIDER")
    if not provider:
        for p in ("gemini", "openai", "anthropic", "nvidia", "perchance"):
            if api_keys.get(p):
                provider = p
                break
    if not provider:
        provider = "gemini"
    return {"provider": provider, "apiKeys": api_keys, "apiUrls": api_urls,
            "models": models, "smart": False}


def llm_complete(system, turns=None, image_data_url=None, settings=None,
                 max_tokens=None, json_mode=False, effort=None, mode="complete"):
    """Convenience wrapper returning (provider, model, text)."""
    settings = settings or load_settings()
    llm = create_llm(settings)
    if not llm.get("ready"):
        raise RuntimeError("no AI provider configured")
    params = {"system": system, "turns": turns or [{"role": "user", "text": ""}],
              "imageDataUrl": image_data_url, "json": json_mode, "effort": effort}
    if max_tokens is not None:
        params["maxTokens"] = max_tokens
    if mode == "stream":
        chunks = []

        def on_tok(t):
            chunks.append(t)

        params["onToken"] = on_tok
        text = llm["stream"](params)
        if not text and chunks:
            text = "".join(chunks)
        return llm["provider"], llm["model"], text
    params["onDelta"] = lambda t: None
    text = llm["complete"](params)
    return llm["provider"], llm["model"], text
