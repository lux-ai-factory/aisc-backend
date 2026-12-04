"""The backend's feature derivation (ADR 0012).

The implementation is shared with the eval worker
(``aisc_plugin_interface.datashape_features``), so a data shape is derived the same
way whether the dataset is local (in-process) or remote (on the worker). This module
keeps the historical import path used by the project router and the seed command.
"""
from aisc_plugin_interface.datashape_features import derive_features

__all__ = ["derive_features"]
