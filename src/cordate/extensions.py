"""Explicit extension entry points or versioned scripts carried by a project."""

from __future__ import annotations

import importlib.metadata
import inspect

from .errors import ResearchError


async def install_extensions(node):
    selected = node.config.deployment.get("extensions", [])
    if not selected:
        return []
    entries = importlib.metadata.entry_points(group="cordate.extensions")
    installed = {}
    for entry in entries:
        installed.setdefault(entry.name, []).append(entry)
    result = []
    for name in selected:
        if name.startswith("script:"):
            from .tools.project_scripts import load_callable

            factory, _ = load_callable(node.config, name)
        else:
            candidates = installed.get(name, [])
            if len(candidates) != 1:
                raise ResearchError(
                    "extension_unavailable",
                    "Install exactly one trusted package providing the configured extension",
                    {"extension": name, "matches": len(candidates)},
                )
            factory = candidates[0].load()
        extension = factory(node)
        if inspect.isawaitable(extension):
            extension = await extension
        if not all(
            callable(getattr(extension, method, None))
            for method in ("reconcile", "prompt")
        ):
            raise ResearchError(
                "extension_protocol", "Extension must implement reconcile and prompt"
            )
        result.append(extension)
    return result
