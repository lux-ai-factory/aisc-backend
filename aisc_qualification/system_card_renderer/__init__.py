"""The pilot AI-card PDF renderer, vendored in-process (WeasyPrint + Jinja2).

Pure Python: payload models, the Jinja template/CSS, and WeasyPrint with a
restricted URL fetcher (only the bundled templates folder and data: URIs).
"""
from .models import SystemCard
from .renderer import (
    RenderingError,
    SystemCardRenderer,
    fetch_allowed,
    restricted_url_fetcher,
)
from .template_engine import TemplateEngine

__all__ = [
    "RenderingError",
    "SystemCard",
    "SystemCardRenderer",
    "TemplateEngine",
    "fetch_allowed",
    "restricted_url_fetcher",
]
