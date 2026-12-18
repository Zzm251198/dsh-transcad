"""dsh-transcad high-performance transport modeling backend (AequilibraE & GMNS aligned).

Core layers:
1. `schema` (`engine.schema`): Single canonical data contract (`RoadClass`, `NodeRecord`,
   `LinkRecord`, `ZoneRecord`, `ConnectorRecord`, `NetworkBundle`), unified boundary loaders
   (`load_network`, `load_od`, `validate_bundle`), and GMNS exporter (`export_gmns`).
2. `network_builder` (`engine.network_builder`): Topology hygiene (planar intersection splitting
   with bridge/tunnel protection, dangling stub pruning, complex intersection consolidation,
   road-class attribute inference).
3. `demand` (`engine.demand`): Four-step front-end over human-planner TAZs (trip generation,
   CSR skim matrix, doubly-constrained gravity model, end-to-end `run_four_step`).
4. `TrafficProject` (`engine.project`): SQLite single-file model database with foreign keys
   and database triggers enforcing node-link-connector topological integrity.
5. `OMXFile` / `open_omx` (`engine.omx`): Open Matrix (OMX v0.2) standard matrix container
   with native HDF5 (`h5py`) + zero-dependency ZIP-NPY dual backend.
6. `CSRGraph` + `TrafficAssignment` (`engine.graph`, `engine.assignment`): Contiguous CSR
   array graph + SciPy C-kernel / flat-array Dijkstra + Bi-conjugate Frank-Wolfe (BFW).
7. `dta` (`engine.dta`): Multi-period Time-Sliced Quasi-DTA (residual queue carry-over),
   Select-Link corridor tracing, and optional `Path4GMNS` adapter.
8. `features` (`engine.features`): Contract-checked single source of truth for learned
   boundary/connector feature extraction, profiles, and scorers.
9. `taz` (`engine.taz`) & `pipeline` (`engine.pipeline`): Pure in-process TAZ cutting/editing
   and TAZ-OD-Fratar-BFW/UE analysis engines.
"""
try:
    import numpy as _np  # noqa: F401
except ImportError as _exc:
    raise ImportError(
        "dsh-transcad transport engine requires 'numpy>=1.24'. "
        "Install dependencies via: pip install -r requirements.txt (or pip install -e .)"
    ) from _exc

from .assignment import SUPPORTED_METHODS, TrafficAssignment, assign_project, assign_project_multiclass, backend_info
from .demand import (
    DEFAULT_LAND_USE_RATES,
    compute_skim_matrix,
    generate_trip_ends,
    run_four_step,
    run_gravity_model,
)
from .dta import (
    has_path4gmns,
    run_path4gmns_optional,
    run_quasi_dta,
    select_link_analysis,
)
from .features import (
    EDGE_FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    NODE_FEATURE_NAMES,
    build_feature_contract,
    compute_feature_checksum,
    extract_edge_feature,
    extract_midlink_node_feature,
    extract_node_feature,
    featurize_edges,
    featurize_nodes,
    klass_rank,
    load_profile,
    load_scorer,
    predict_logistic_prob,
    score_logistic_vec,
    validate_model_contract,
)
from .graph import CSRGraph, has_scipy_csgraph
from .network_builder import (
    audit_topology_connectivity,
    build_clean_network,
    consolidate_complex_intersections,
    infer_missing_attributes,
    prune_dangling_stubs,
    snap_bundle_endpoints,
    split_planar_intersections,
)
from .omx import OMX_VERSION, OMXFile, detect_omx_backend, has_h5py, open_omx
from .odme import calibrate_od_matrix
from .pipeline import run_analysis
from .project import SCHEMA_VERSION, TrafficProject
from .validation import load_observed_counts, validate_link_flows, validate_project_run
from .schema import (
    SCHEMA_CONTRACT_VERSION,
    ConnectorRecord,
    LinkRecord,
    NetworkBundle,
    NodeRecord,
    RoadClass,
    ZoneRecord,
    export_gmns,
    is_expressway_class,
    is_minor_class,
    load_network,
    load_od,
    normalize_road_class,
    road_class_defaults,
    road_class_rank,
    validate_bundle,
)
from .staging import atomic_write_files
from .taz import check_taz_od_parity, remap_od_by_overlap, run_taz

__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA_CONTRACT_VERSION",
    "FEATURE_SCHEMA_VERSION",
    "OMX_VERSION",
    "SUPPORTED_METHODS",
    "EDGE_FEATURE_NAMES",
    "NODE_FEATURE_NAMES",
    "DEFAULT_LAND_USE_RATES",
    "RoadClass",
    "NodeRecord",
    "LinkRecord",
    "ZoneRecord",
    "ConnectorRecord",
    "NetworkBundle",
    "normalize_road_class",
    "road_class_rank",
    "road_class_defaults",
    "is_expressway_class",
    "is_minor_class",
    "load_network",
    "load_od",
    "validate_bundle",
    "export_gmns",
    "build_clean_network",
    "audit_topology_connectivity",
    "snap_bundle_endpoints",
    "infer_missing_attributes",
    "split_planar_intersections",
    "prune_dangling_stubs",
    "consolidate_complex_intersections",
    "generate_trip_ends",
    "compute_skim_matrix",
    "run_gravity_model",
    "run_four_step",
    "run_quasi_dta",
    "select_link_analysis",
    "has_path4gmns",
    "run_path4gmns_optional",
    "TrafficProject",
    "OMXFile",
    "open_omx",
    "detect_omx_backend",
    "has_h5py",
    "CSRGraph",
    "has_scipy_csgraph",
    "TrafficAssignment",
    "assign_project",
    "assign_project_multiclass",
    "backend_info",
    "klass_rank",
    "compute_feature_checksum",
    "build_feature_contract",
    "validate_model_contract",
    "extract_edge_feature",
    "extract_node_feature",
    "extract_midlink_node_feature",
    "featurize_edges",
    "featurize_nodes",
    "score_logistic_vec",
    "predict_logistic_prob",
    "load_profile",
    "load_scorer",
    "atomic_write_files",
    "check_taz_od_parity",
    "remap_od_by_overlap",
    "load_observed_counts",
    "validate_link_flows",
    "validate_project_run",
    "calibrate_od_matrix",
    "run_taz",
    "run_analysis",
]
