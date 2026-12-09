PROVIDERS: dict[str, dict] = {
    "google": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1"},
    "nvidia": {"base_url": "https://integrate.api.nvidia.com/v1"},
    "nvidia-images": {"base_url": "https://ai.api.nvidia.com/v1"},
    "groq": {"base_url": "https://api.groq.com/openai/v1"},
}

# Ordered text-to-speech rotation.  New OpenAI-compatible speech models only
# need an entry here: provider endpoint, request options, voices and audio
# layout stay declarative instead of growing provider-specific call paths.
SPEECH_MODEL_SLOTS: list[dict] = [
    {
        "provider_id": "openrouter",
        "name": "heygen/heygen-voice-1-turbo:free",
        "label": "HeyGen Voice 1 Turbo",
        "api": "openai-speech",
        "path": "/audio/speech",
        "voices": (
            "nadine", "tabitha", "bram", "gareth", "noelle", "meredith",
            "sabrina", "lucian", "weston", "vincent",
        ),
        "default_voice": "nadine",
        "response_format": "pcm",
        "audio": {"encoding": "s16le", "sample_rate": 44100, "channels": 1},
        "max_characters": 5000,
        "timeout": (10, 60),
    },
]

REASONING_EFFORT = "high"
_REASONING_RANK = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4}


def select_reasoning_effort(*requested: str | None) -> str:
    """Return the strongest portable effort, with ``high`` as the floor."""
    values = []
    for value in requested:
        normalized = str(value or "").strip().lower()
        if normalized in ("max", "xhigh"):
            normalized = "high"
        if normalized in _REASONING_RANK:
            values.append(normalized)
    return max([REASONING_EFFORT, *values], key=_REASONING_RANK.get)


def reasoning_request_kwargs(provider_id: str, slot: dict) -> dict:
    """Build provider-native reasoning parameters for chat, agents and workers."""
    effort = select_reasoning_effort(slot.get("reasoning_effort"))
    if provider_id in ("google", "groq"):
        return {"reasoning_effort": effort}
    if provider_id == "openrouter":
        return {"extra_body": {"reasoning": {"enabled": True, "effort": effort}}}
    if provider_id == "nvidia" and slot.get("enable_thinking", True):
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}
    return {}


def _slot(provider_id: str, name: str, max_tokens: int | None = None) -> dict:
    slot = {
        "provider_id": provider_id,
        "name": name,
        "max_tokens": max_tokens,
        "reasoning_effort": REASONING_EFFORT,
    }
    if provider_id == "nvidia":
        slot["enable_thinking"] = True
    return slot


MODEL_SLOTS: list[dict] = [
    _slot("google", "gemini-4-hydrogen"),
    _slot("google", "gemini-flash-latest"),
    _slot("openrouter", "~recursive/flint-latest:free"),
    _slot("google", "gemini-3.8-flash"),
    _slot("google", "gemini-3.7-flash"),
    _slot("google", "gemini-3.6-flash"),
    _slot("google", "gemini-3.5-flash"),
    _slot("google", "gemini-3.1-flash-lite"),
    _slot("google", "gemini-3-flash-preview"),
    _slot("google", "gemini-flash-lite-latest"),
    _slot("google", "gemini-2.5-flash"),
    _slot("google", "gemini-2.5-flash-lite"),
    _slot("google", "gemma-4-31b-it"),
    _slot("google", "gemma-4-26b-a4b-it"),
    _slot("groq", "openai/gpt-oss-120b", 4096),
    _slot("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", 16384),
    _slot("nvidia", "minimaxai/minimax-m3.1-flash", 16384),
    _slot("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", 16384),
    _slot("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", 16384),
    _slot("openrouter", "particle-ai/particle-1:free")
]

AGENT_MODEL_SLOTS: list[dict] = [
    _slot("nvidia", "moonshotai/kimi-k3.1-pro", 65536),
    _slot("nvidia", "minimaxai/minimax-m3.1-flash", 65536),
    _slot("nvidia", "z-ai/glm-5.3-flash", 131072),
    _slot("google", "gemini-4-hydrogen"),
    _slot("nvidia", "mistralai/mistral-large-4-1t-a52b", 262144),
    _slot("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", 32768),
    _slot("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", 131072),
    _slot("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", 16384),
    _slot("google", "gemini-3.8-flash"),
    _slot("google", "gemini-3.7-flash"),
    _slot("google", "gemini-3.6-flash"),
    _slot("google", "gemini-3.5-flash"),
    _slot("google", "gemini-3.1-flash-lite"),
    _slot("google", "gemma-4-31b-it"),
    _slot("groq", "qwen/qwen3.8-27b", 4096),
    _slot("groq", "openai/gpt-oss-120b", 4096),
    _slot("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free"),
    _slot("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
    _slot("openrouter", "dots-studio/dots-3-note-preview:free"),
]

DECISION_API_URL = "https://openrouter.ai/api/alpha/decisions"
DECISION_MODEL_SLOTS: list[dict] = [
    {
        "provider_id": "openrouter", "name": "perplexity/pplx-decider-v1.3:free",
        "api": "decisions", "question": ("noul", "choice", "score"),
        "max_tokens": 0, "timeout": 12.0,
    },
    {
        "provider_id": "openrouter", "name": "respan/span-01-lite:free",
        "api": "decisions", "question": ("noul",),
        "max_tokens": 0, "timeout": 12.0,
    },
    {
        "provider_id": "openrouter", "name": "perplexity/pplx-decider-flash-v1.3:free",
        "api": "decisions", "question": ("noul", "choice", "score"),
        "max_tokens": 0, "timeout": 12.0,
    },
    {
        "provider_id": "nvidia", "name": "nvidia/nemotron-3.5-bolt-e4b",
        "api": "chat", "question": ("choice", "text"),
        "max_tokens": 128, "timeout": 12.0, "enable_thinking": False,
    },
    {
        "provider_id": "google", "name": "gemini-2.5-flash",
        "api": "chat", "question": ("noul", "choice", "text"),
        "max_tokens": 256, "timeout": 15.0,
    },
]

PAID_TYPED_DECISION_MODELS: tuple[str, ...] = ("typesafe/jev-1.13",)

SUBAGENT_INTELLIGENCE_LEVELS: tuple[str, ...] = ("high", "medium", "low")
DEFAULT_SUBAGENT_INTELLIGENCE = "medium"
SUBAGENT_FALLBACK_LADDER: dict[str, tuple[str, ...]] = {
    "high": ("high", "medium", "low"),
    "medium": ("medium", "low"),
    "low": ("low",),
}

# Live-probed tool-calling evidence. Unknown models fail closed.
TOOL_CALLING_MODELS: dict[str, set[str]] = {
    "openrouter": {
        "~recursive/flint-latest:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3.5-lightning:free",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        "cohere/north-mini-code:free",
        "dots-studio/dots-3-note-preview:free",
        "google/gemma-4-31b-it:free",
        "google/gemma-4-26b-a4b-it:free",
        "liquid/lfm-2.5-2.6b:free",
        "recursive/flint-v1.0:free",
        "xingchen-agi/xing4.0-29b-a4b:free",
    },
    "nvidia": {
        "nvidia/nemotron-3-ultra-550b-a55b",
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "nvidia/nemotron-3.5-lightning-30b-a3b",
        "moonshotai/kimi-k3.1-pro",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "nvidia/nemotron-3.5-bolt-e4b",
        "minimaxai/minimax-m3.1-flash",
        "z-ai/glm-5.3-flash",
        "stepfun-ai/step-5-preview",
        "mistralai/mistral-large-4-1t-a52b",
        "google/gemma-4-31b-it",
        "openai/gpt-oss-20b",
    },
    "groq": {"openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"},
    "google": {
        "gemini-4-hydrogen",
        "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash",
        "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
        "gemini-3-flash-preview", "gemini-flash-latest", "gemini-flash-lite-latest",
        "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    },
}

# The editable registry: [provider, model, capability].
SUBAGENT_MODELS: list[list[str]] = [
    ["google", "gemini-4-hydrogen", "high"],
    ["google", "gemini-3.8-flash", "high"],
    ["nvidia", "minimaxai/minimax-m3.1-flash", "high"],
    ["groq", "qwen/qwen3.8-27b", "high"],
    ["nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", "high"],
    ["openrouter", "nvidia/nemotron-3.5-super-vl:free", "high"],
    ["nvidia", "nvidia/nemotron-3-ultra-550b-a55b", "high"],
    ["openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", "high"],
    ["nvidia", "stepfun-ai/step-5-preview", "high"],
    ["nvidia", "mistralai/mistral-large-4-1t-a52b", "high"],
    ["google", "gemini-3.7-flash", "high"],
    ["nvidia", "moonshotai/kimi-k3.1-pro", "high"],
    ["nvidia", "z-ai/glm-5.3-flash", "high"],
    ["groq", "openai/gpt-oss-120b", "medium"],
    ["google", "gemini-3.6-flash", "medium"],
    ["google", "gemini-3.5-flash", "medium"],
    ["google", "gemma-4-31b-it", "medium"],
    ["openrouter", "google/gemma-4-31b-it:free", "medium"],
    ["openrouter", "dots-studio/dots-3-note-preview:free", "medium"],
    ["nvidia", "google/gemma-4-31b-it", "medium"],
    ["google", "gemini-2.5-flash", "low"],
    ["google", "gemini-2.5-flash-lite", "low"],
    ["google", "gemini-3.1-flash-lite", "low"],
    ["google", "gemini-3.5-flash-lite", "low"],
    ["google", "gemini-flash-lite-latest", "low"],
    ["google", "gemini-flash-latest", "low"],
    ["google", "gemini-3-flash-preview", "low"],
    ["google", "gemma-4-26b-a4b-it", "low"],
    ["openrouter", "google/gemma-4-26b-a4b-it:free", "low"],
    ["openrouter", "nvidia/nemotron-3.5-lightning:free", "low"],
    ["nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", "low"],
    ["nvidia", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", "low"],
    ["openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free", "low"],
    ["groq", "openai/gpt-oss-20b", "low"],
    ["nvidia", "openai/gpt-oss-20b", "low"],
    ["openrouter", "cohere/north-mini-code:free", "low"],
    ["openrouter", "liquid/lfm-2.5-2.6b:free", "low"],
    ["openrouter", "recursive/flint-v1.0:free", "low"],
    ["openrouter", "xingchen-agi/xing4.0-29b-a4b:free", "low"],
    ["nvidia", "nvidia/nemotron-3.5-bolt-e4b", "low"],
]

_SUBAGENT_OUTPUT_CEILING = {"openrouter": 32768, "groq": 3072}
SUBAGENT_TIERS: dict[str, list[dict]] = {
    level: [
        {
            "provider_id": provider_id,
            "name": name,
            "max_tokens": _SUBAGENT_OUTPUT_CEILING.get(provider_id),
            "reasoning": True,
            "reasoning_effort": REASONING_EFFORT,
            "free": True,
        }
        for provider_id, name, capability in SUBAGENT_MODELS
        if capability == level
    ]
    for level in SUBAGENT_INTELLIGENCE_LEVELS
}

FREE_BY_CONSTRUCTION_PROVIDERS: frozenset[str] = frozenset({
    "nvidia", "groq", "nvidia-images",
})
_GOOGLE_BILLED_TAGS: tuple[str, ...] = ("pro", "argon", "image")


def is_free_route(provider_id: str, model_name: str | None) -> bool:
    """Return whether a route is free by provider rule; unknown routes fail closed."""
    if not model_name:
        return False
    if provider_id == "openrouter":
        return model_name.endswith(":free")
    if provider_id == "google":
        if any(tag in model_name for tag in _GOOGLE_BILLED_TAGS):
            return False
        return any(tag in model_name for tag in ("flash", "lite", "gemma", "hydrogen"))
    return provider_id in FREE_BY_CONSTRUCTION_PROVIDERS


def free_route_violations(registries: dict | None = None) -> list[tuple[str, str]]:
    """List every paid route in the supplied or default model registries."""
    if registries is None:
        registries = {
            "MODEL_SLOTS": MODEL_SLOTS,
            "AGENT_MODEL_SLOTS": AGENT_MODEL_SLOTS,
            "DECISION_MODEL_SLOTS": DECISION_MODEL_SLOTS,
            "SPEECH_MODEL_SLOTS": SPEECH_MODEL_SLOTS,
            "SUBAGENT_TIERS": SUBAGENT_TIERS,
        }
    offenders = []
    for label, registry in registries.items():
        groups = registry.values() if label == "SUBAGENT_TIERS" else (registry,)
        for entries in groups:
            for entry in entries:
                if not is_free_route(entry["provider_id"], entry["name"]):
                    offenders.append((entry["provider_id"], entry["name"]))
    return sorted(set(offenders))


def normalize_intelligence_level(level: str | None) -> str:
    """Map a caller-supplied level onto one of the three known levels."""
    if not isinstance(level, str):
        return DEFAULT_SUBAGENT_INTELLIGENCE
    value = level.strip().lower()
    if value in SUBAGENT_INTELLIGENCE_LEVELS:
        return value
    if value in ("hi", "strongest", "best", "max"):
        return "high"
    if value in ("mid", "default", "normal", "balanced"):
        return "medium"
    if value in ("lo", "cheap", "fast", "minimal"):
        return "low"
    return DEFAULT_SUBAGENT_INTELLIGENCE


def subagent_tier(level: str | None) -> list[dict]:
    """Return the registered models of one intelligence level."""
    return SUBAGENT_TIERS.get(normalize_intelligence_level(level), [])


def get_subagent_rotation(level: str | None) -> list[dict]:
    """Return the requested tier followed by its lower-tier fallbacks."""
    tier_name = normalize_intelligence_level(level)
    entries = []
    seen = set()
    for tier in SUBAGENT_FALLBACK_LADDER.get(tier_name, (tier_name,)):
        for entry in SUBAGENT_TIERS.get(tier, []):
            key = (entry["provider_id"], entry["name"])
            if key in seen:
                continue
            seen.add(key)
            routed = dict(entry)
            routed["tier"] = tier
            entries.append(routed)
    return entries


def subagent_model_ids(level: str | None = None) -> list[str]:
    """Return human-readable provider/model ids for one or every level."""
    levels = [level] if level else list(SUBAGENT_INTELLIGENCE_LEVELS)
    return [
        f"{entry['provider_id']}/{entry['name']}"
        for current in levels
        for entry in SUBAGENT_TIERS.get(normalize_intelligence_level(current), [])
    ]


VISION_CAPABLE_MODELS: dict[str, set[str]] = {
    "nvidia": {
        "moonshotai/kimi-k3.1-pro",
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "minimaxai/minimax-m3.1-flash",
    },
    "google": {
        "gemini-4-hydrogen", "gemini-flash-latest", "gemini-3.8-flash",
        "gemini-3.5-flash", "gemini-3.6-flash", "gemini-3-flash-preview",
        "gemini-3.1-flash-lite", "gemini-3.1-flash-lite-preview",
        "gemini-flash-lite-latest", "gemma-4-31b-it", "gemma-4-26b-a4b-it",
        "gemini-flash-latest", "gemini-3.7-flash",
    },
    "openrouter":{
        "nvidia/nemotron-3.5-super-vl:free",
        "particle-ai/particle-1:free"
    }
}


def model_supports_vision(provider_id: str, model_name: str | None) -> bool:
    """Return whether this exact provider/model accepted image input in a probe."""
    return bool(model_name) and model_name in VISION_CAPABLE_MODELS.get(provider_id, set())


def model_supports_tools(provider_id: str, model_name: str | None) -> bool:
    """Return whether this exact provider/model has tool-calling evidence."""
    return bool(model_name) and model_name in TOOL_CALLING_MODELS.get(provider_id, set())


IMAGE_MODEL_SLOTS: list[dict] = [
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-3.1-flash-image-preview", "label": "Gemini 3.1 Flash Image",
     "free": False},
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-3-pro-image-preview", "label": "Gemini 3 Pro Image",
     "free": False},
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-3.1-flash-image", "label": "Gemini 3.1 Flash Image (GA)",
     "free": False},
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-3-pro-image", "label": "Gemini 3 Pro Image (GA)",
     "free": False},
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-3.1-flash-lite-image", "label": "Gemini 3.1 Flash Lite Image",
     "free": False},
    {"provider_id": "google", "api": "google-image",
     "name": "gemini-2.5-flash-image", "label": "Gemini 2.5 Flash Image",
     "free": False},

    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "black-forest-labs/flux-3-image-klein",
        "label": "FLUX.3 Image Klein",
        "cfg_scale": {"min": 1.0, "max": 20.0, "default": 3.5},
        "steps": {"min": 1, "max": 50, "default": 30},
        "prompt_max_len": 2000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": True,
        "supports_image_input": True,
        "hosted_available": True,
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "black-forest-labs/flux.2-klein-4b",
        "label": "FLUX.2 Klein 4B",
        "cfg_scale": {"min": 0.0, "max": 1.0, "default": 1.0},
        "steps": {"min": 1, "max": 4, "default": 4},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": False,
        "supports_image_input": True,
        "hosted_available": True,
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "black-forest-labs/flux.1-dev",
        "label": "FLUX.1 Dev",
        "cfg_scale": {"min": 1.0, "max": 9.0, "default": 5.0, "exclusive_min": True},
        "steps": {"min": 5, "max": 100, "default": 50},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": (768, 832, 896, 960, 1024, 1088, 1152, 1216, 1280, 1344),
        "supports_negative_prompt": False,
        "supports_image_input": False,
        "hosted_available": True,
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "black-forest-labs/flux.1-schnell",
        "label": "FLUX.1 Schnell",
        "cfg_scale": {"min": 0.0, "max": 1.0, "default": 0.0},
        "steps": {"min": 1, "max": 4, "default": 4},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": (768, 832, 896, 960, 1024, 1088, 1152, 1216, 1280, 1344),
        "supports_negative_prompt": False,
        "supports_image_input": False,
        "hosted_available": True,
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "black-forest-labs/flux.1-kontext-dev",
        "label": "FLUX.1 Kontext Dev",
        "cfg_scale": {"min": 1.0, "max": 9.0, "default": 3.5, "exclusive_min": True},
        "steps": {"min": 5, "max": 100, "default": 30},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": (672, 688, 720, 752, 800, 832, 880, 944, 1024, 1104,
                      1184, 1248, 1328, 1392, 1456, 1504, 1568),
        "supports_negative_prompt": False,
        "supports_image_input": True,
        "requires_image": True,
        "hosted_available": True,
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "qwen/qwen-image",
        "label": "Qwen Image (self-hosted)",
        "cfg_scale": {"min": 1.0, "max": 20.0, "default": 4.0},
        "steps": {"min": 1, "max": 50, "default": 20},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": False,
        "supports_image_input": True,
        "hosted_available": False,
        "hosted_note": ("qwen/qwen-image is a self-hosted NVIDIA NIM (SGlang "
                        "Diffusion on Blackwell/Hopper). It is not served from "
                        "ai.api.nvidia.com and returns HTTP 404 there."),
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "qwen/qwen-image-edit",
        "label": "Qwen Image Edit (self-hosted)",
        "cfg_scale": {"min": 1.0, "max": 20.0, "default": 4.0},
        "steps": {"min": 1, "max": 50, "default": 20},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": False,
        "supports_image_input": True,
        "requires_image": True,
        "hosted_available": False,
        "hosted_note": ("qwen/qwen-image-edit is a self-hosted NVIDIA NIM and "
                        "is not served from ai.api.nvidia.com (HTTP 404)."),
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "nvidia/qwen-image-edit-nvpcb-ovsl2sl",
        "label": "Qwen Image Edit PCB (self-hosted)",
        "cfg_scale": {"min": 1.0, "max": 20.0, "default": 4.0},
        "steps": {"min": 1, "max": 50, "default": 20},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": False,
        "supports_image_input": True,
        "requires_image": True,
        "hosted_available": False,
        "hosted_note": ("nvidia/qwen-image-edit-nvpcb-ovsl2sl is a self-hosted "
                        "NVIDIA NIM for PCB inspection and is not served from "
                        "ai.api.nvidia.com (HTTP 404)."),
    },
    {
        "provider_id": "nvidia-images",
        "api": "nvidia-genai",
        "name": "stabilityai/stable-diffusion-3.5-large",
        "label": "Stable Diffusion 3.5 Large (self-hosted)",
        "cfg_scale": {"min": 1.0, "max": 10.0, "default": 4.0},
        "steps": {"min": 1, "max": 100, "default": 30},
        "prompt_max_len": 10000,
        "size_max_pixels": 1062400,
        "size_enum": tuple(range(512, 1569, 16)),
        "supports_negative_prompt": True,
        "supports_image_input": False,
        "hosted_available": False,
        "hosted_note": ("stabilityai/stable-diffusion-3.5-large is a "
                        "self-hosted NVIDIA NIM and is not served from "
                        "ai.api.nvidia.com (HTTP 404)."),
    },
]
