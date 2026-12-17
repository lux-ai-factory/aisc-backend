"""The ontology builder, vendored as a backend service layer (ADR 0022).

`airo_min` is the deterministic AIRO/VAIR graph builder ported from the pilot
qualification service. It is pure Python (rdflib), in-process, with no HTTP
service or tokens. Data files (`airo/airo.ttl`, `airo/vair.ttl`,
`annexPoints.json`) live beside this package.
"""
from .airo_min.build import QUAL, build_graph
from .airo_min.graph import graph_digest
from .airo_min.patch import apply_patch
from .airo_min.schema import AIRO
from .airo_min.vair_terms import is_term_for, terms_for, vocabularies
from .airo_min.vair_vocab import MODEL_TERMS, label_of
from .airo_min.validate import validate
from .airo_min.view import build_view

__all__ = [
    "AIRO",
    "MODEL_TERMS",
    "QUAL",
    "apply_patch",
    "build_graph",
    "build_view",
    "graph_digest",
    "is_term_for",
    "label_of",
    "terms_for",
    "validate",
    "vocabularies",
]
