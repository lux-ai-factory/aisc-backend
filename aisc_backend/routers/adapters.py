"""The adapter and preset catalogue (ADR 0009).

The webapp renders the simple preset forms and the "Custom" adapter-plus-config
form from this. Manifests come from the plugin-manager, which discovers adapters
in plugin packages alongside the standard library.
"""
from ninja import Router

from aisc_plugins.routers.plugin import plugin_loader
from aisc_plugin_interface.adapters import ADAPTER_ABI_VERSION, registry

router = Router(tags=["adapters"])


@router.get("/adapters", response=dict)
async def list_adapters(request):
    """Every known adapter, keyed by package and version, with its config schema.

    The response also carries the **protocol registry** (ADR 0009 D-12): the target
    protocols a component may be configured with, so the form renders them as a
    choice rather than a free-text field. ``face`` marks the protocols a plugin can
    be handed (the ones a slot's ``accepts`` names).
    """
    return {
        "abi_version": ADAPTER_ABI_VERSION,
        "protocols": [
            {"id": info.id, "label": info.label, "face": info.face}
            for info in registry.protocols()
        ],
        "packages": plugin_loader.list_adapters(refresh=True),
    }


@router.get("/presets", response=list[dict])
async def list_presets(request):
    """The preset forms (llm, agent, model-api, dataset, model-file) and any a
    plugin package ships."""
    seen: dict[str, dict] = {}
    for versions in plugin_loader.list_adapters(refresh=True).values():
        for entry in versions.values():
            for preset in entry.get("presets", []):
                seen.setdefault(preset["id"], preset)
    return list(seen.values())


@router.get("/faces", response=dict)
async def list_faces(request):
    """The face catalogue (ADR 0010): each face's **run-time parameters**.

    A plugin slot's face (the protocol it speaks, from its ``accepts``) declares the
    options a run sets per bound slot — ``openai-chat`` carries ``model``. The Start
    Evaluation page renders them; the bound component's config supplies the default.
    """
    from aisc_plugin_interface.adapters import FACES

    return {
        "faces": [
            {
                "id": face.id,
                "parameters": [param.model_dump(mode="json") for param in face.parameters],
            }
            for face in FACES.values()
        ]
    }
