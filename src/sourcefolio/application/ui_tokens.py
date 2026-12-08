from __future__ import annotations

_TOKENS: dict[str, str] = {
    "bg": "#0c0e15",
    "surface": "#131622",
    "surface-2": "#1d202d",
    "border": "#2b2d3e",
    "border-strong": "#3c3f52",
    "text": "#f1f3f9",
    "text-muted": "#b3b8c7",
    "text-faint": "#8b91a5",
    "accent": "#8b5cf6",
    "accent-strong": "#a78bfa",
    "accent-on": "#ffffff",
    "accent-hover": "#7c3aed",
    "accent-soft": "#2a2140",
    "accent-muted-1": "rgba(139, 92, 246, 0.2)",
    "accent-muted-2": "rgba(139, 92, 246, 0.3)",
    "accent-muted-3": "rgba(139, 92, 246, 0.4)",
    "accent-muted-4": "rgba(139, 92, 246, 0.5)",
    "accent-contrast": "#ddd6fe",
    "complete": "#34d399",
    "complete-soft": "#143527",
    "partial": "#fbbf24",
    "partial-soft": "#3a2c10",
    "drop": "#fb7185",
    "drop-soft": "#3d1a22",
    "info": "#22d3ee",
    "c0": "#a78bfa",
    "c1": "#34d399",
    "c2": "#fbbf24",
    "c3": "#f472b6",
    "c4": "#8b5cf6",
    "c5": "#2dd4bf",
    "c6": "#38bdf8",
    "c7": "#facc15",
    "r-sm": "6px",
    "r": "10px",
    "shadow": "0 1px 2px rgba(0,0,0,.5), 0 8px 24px rgba(0,0,0,.45)",
    "shadow-hard": "0 0 12px -2px rgba(139, 92, 246, 0.45)",
    "glow": "0 0 16px -2px rgba(139, 92, 246, 0.35)",
    "backdrop": "rgba(0,0,0,.55)",
    "backdrop-dim": "rgba(20,20,18,.34)",
    "drawer-shadow": "-12px 0 40px rgba(0, 0, 0, 0.5)",
    "dot-ring": "rgba(0,0,0,.25)",
    "mono": 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
    "sans": '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,'
    ' "Helvetica Neue", Arial, sans-serif',
}

_ORDER = tuple(_TOKENS)


def token(key: str) -> str:
    try:
        return _TOKENS[key]
    except KeyError:
        raise ValueError(f"unknown ui token: {key}") from None


def render_tokens() -> str:
    lines = [":root {"]
    for key in _ORDER:
        lines.append(f"  --{key}: {_TOKENS[key]};")
    lines.append("  --serif: var(--sans);")
    lines.append("}")
    return "\n".join(lines) + "\n"
