#!/usr/bin/env python
"""Open Matrix (OMX v0.2) reader/writer with dual HDF5 & zero-dependency ZIP-NPY backends.

Follows the Open Matrix (OMX) v0.2 specification used by AequilibraE, ActivitySim, CUBE & TransCAD:
- Root attributes: `OMX_VERSION = "0.2"`, `SHAPE = (n_rows, n_cols)`
- Matrices under `/data/<name>` (2D float64 arrays)
- Zone index mappings under `/lookup/<name>` (1D ordered zone IDs, e.g. `zone_id`)

Backend strategy:
- If `h5py` is installed and format is `hdf5` (or `auto`), reads/writes native HDF5 `.omx` files
  directly interoperable with AequilibraE / TransCAD / ActivitySim.
- When `h5py` is not installed (zero-dependency mode), transparently uses a standard ZIP container
  (`omx_manifest.json` + `data/<name>.npy` + `lookup/<name>.npy`) carrying the exact same OMX v0.2
  logical structure. `open_omx()` auto-detects the wire format via file magic bytes.
"""
from __future__ import annotations

import csv
import io
import json
import os
import zipfile
from typing import Any

import numpy as np

OMX_VERSION = "0.2"
_HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"
_ZIP_MAGIC = b"PK\x03\x04"

try:
    import h5py as _h5py  # type: ignore
except Exception:
    _h5py = None


def has_h5py() -> bool:
    return _h5py is not None


def detect_omx_backend(path: str) -> str:
    if not os.path.exists(path):
        return "hdf5" if _h5py is not None else "zip-npy"
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head.startswith(_HDF5_MAGIC):
        return "hdf5"
    if head.startswith(_ZIP_MAGIC):
        return "zip-npy"
    raise ValueError(f"Unrecognized OMX file magic in {path!r}: {head!r}")


def _parse_zone_label(val: Any) -> int | str:
    if isinstance(val, (int, np.integer)):
        return int(val)
    s = str(val).strip()
    try:
        f = float(s)
        if f.is_integer():
            return int(f)
    except ValueError:
        pass
    return s


class OMXFile:
    """In-memory / disk-backed Open Matrix (OMX v0.2) container."""

    def __init__(
        self,
        shape: tuple[int, int] | None = None,
        *,
        omx_version: str = OMX_VERSION,
        attributes: dict[str, Any] | None = None,
    ):
        self.omx_version = str(omx_version)
        self.shape: tuple[int, int] | None = (int(shape[0]), int(shape[1])) if shape is not None else None
        self.attributes: dict[str, Any] = dict(attributes or {})
        self.matrices: dict[str, np.ndarray] = {}
        self.matrix_attrs: dict[str, dict[str, Any]] = {}
        self.lookups: dict[str, list[int | str]] = {}
        self.backend_used: str = "memory"

    # ------------------------------------------------------------------ Matrices & Lookups

    def add_matrix(
        self,
        name: str,
        array: Any,
        *,
        attrs: dict[str, Any] | None = None,
        dtype: Any = np.float64,
    ) -> np.ndarray:
        arr = np.asarray(array, dtype=dtype)
        if arr.ndim != 2:
            raise ValueError(f"OMX matrix '{name}' must be 2D, got shape {arr.shape}")
        if self.shape is None:
            self.shape = (int(arr.shape[0]), int(arr.shape[1]))
        elif tuple(arr.shape) != self.shape:
            raise ValueError(f"OMX matrix '{name}' shape {arr.shape} != container shape {self.shape}")
        self.matrices[str(name)] = np.ascontiguousarray(arr)
        self.matrix_attrs[str(name)] = dict(attrs or {})
        return self.matrices[str(name)]

    def get_matrix(self, name: str | None = None) -> np.ndarray:
        if not self.matrices:
            raise KeyError("OMX container holds no matrices")
        if name is None:
            name = next(iter(self.matrices))
        if name not in self.matrices:
            raise KeyError(f"Matrix '{name}' not found; available: {list(self.matrices)}")
        return self.matrices[name]

    def list_matrices(self) -> list[str]:
        return list(self.matrices.keys())

    def add_lookup(self, name: str, labels: list[Any] | np.ndarray) -> list[int | str]:
        parsed = [_parse_zone_label(v) for v in list(labels)]
        if self.shape is not None and len(parsed) not in self.shape:
            raise ValueError(
                f"OMX lookup '{name}' length {len(parsed)} does not match container shape {self.shape}"
            )
        if len(set(parsed)) != len(parsed):
            raise ValueError(f"OMX lookup '{name}' contains duplicate zone labels")
        self.lookups[str(name)] = parsed
        return parsed

    def get_lookup(self, name: str | None = None) -> list[int | str]:
        if name is not None:
            if name not in self.lookups:
                raise KeyError(f"Lookup '{name}' not found; available: {list(self.lookups)}")
            return list(self.lookups[name])
        for cand in ("zone_id", "zones", "NO", "TAZ"):
            if cand in self.lookups:
                return list(self.lookups[cand])
        if self.lookups:
            return list(next(iter(self.lookups.values())))
        n = self.shape[0] if self.shape else 0
        return list(range(1, n + 1))

    # ------------------------------------------------------------------ Persistence

    def save(self, path: str, *, format: str = "auto") -> dict[str, Any]:
        """Persist OMX container to disk (`auto`, `hdf5`, or `zip-npy`)."""
        if self.shape is None:
            raise ValueError("Cannot save empty OMX container without shape")
        fmt = format.lower().strip()
        if fmt == "auto":
            fmt = "hdf5" if _h5py is not None else "zip-npy"
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)

        if fmt == "hdf5":
            if _h5py is None:
                raise RuntimeError("h5py is not installed; use format='zip-npy' or install h5py")
            with _h5py.File(path, "w") as hf:
                hf.attrs["OMX_VERSION"] = self.omx_version.encode("utf-8")
                hf.attrs["SHAPE"] = np.array(self.shape, dtype=np.int64)
                for k, v in self.attributes.items():
                    hf.attrs[str(k)] = json.dumps(v) if isinstance(v, (dict, list)) else v
                g_data = hf.create_group("data")
                for name, arr in self.matrices.items():
                    ds = g_data.create_dataset(name, data=arr, compression="gzip", compression_opts=1)
                    for k, v in self.matrix_attrs.get(name, {}).items():
                        ds.attrs[str(k)] = v
                g_lookup = hf.create_group("lookup")
                for name, labels in self.lookups.items():
                    if all(isinstance(v, int) for v in labels):
                        g_lookup.create_dataset(name, data=np.array(labels, dtype=np.int64))
                    else:
                        dt = _h5py.string_dtype(encoding="utf-8")
                        g_lookup.create_dataset(name, data=np.array([str(v) for v in labels], dtype=object), dtype=dt)
            self.backend_used = "hdf5"
        elif fmt == "zip-npy":
            manifest = {
                "OMX_VERSION": self.omx_version,
                "SHAPE": [int(self.shape[0]), int(self.shape[1])],
                "attributes": self.attributes,
                "matrices": {
                    name: {
                        "dtype": str(arr.dtype),
                        "shape": list(arr.shape),
                        "attrs": self.matrix_attrs.get(name, {}),
                    }
                    for name, arr in self.matrices.items()
                },
                "lookups": {
                    name: {
                        "count": len(labels),
                        "is_int": all(isinstance(v, int) for v in labels),
                    }
                    for name, labels in self.lookups.items()
                },
            }
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                zf.writestr("omx_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                for name, arr in self.matrices.items():
                    buf = io.BytesIO()
                    np.save(buf, arr, allow_pickle=False)
                    zf.writestr(f"data/{name}.npy", buf.getvalue())
                for name, labels in self.lookups.items():
                    buf = io.BytesIO()
                    if all(isinstance(v, int) for v in labels):
                        np.save(buf, np.array(labels, dtype=np.int64), allow_pickle=False)
                        zf.writestr(f"lookup/{name}.npy", buf.getvalue())
                    else:
                        zf.writestr(f"lookup/{name}.json", json.dumps(labels, ensure_ascii=False))
            self.backend_used = "zip-npy"
        else:
            raise ValueError(f"Unsupported OMX format: {format!r}")

        res = {
            "ok": True,
            "path": os.path.abspath(path),
            "backend": self.backend_used,
            "standard_hdf5": self.backend_used == "hdf5",
            "omx_version": self.omx_version,
            "shape": list(self.shape),
            "matrices": self.list_matrices(),
            "lookups": list(self.lookups.keys()),
            "bytes": os.path.getsize(path),
        }
        if self.backend_used != "hdf5":
            res["interoperability_warning"] = (
                "h5py is not installed; file was saved as an internal ZIP-NPY container rather than "
                "standard HDF5 OMX v0.2. Install h5py for native TransCAD/AequilibraE/ActivitySim exchange."
            )
        return res

    @classmethod
    def load(cls, path: str) -> "OMXFile":
        fmt = detect_omx_backend(path)
        if fmt == "hdf5":
            if _h5py is None:
                raise RuntimeError(f"{path} is an HDF5 OMX file but h5py is not installed")
            with _h5py.File(path, "r") as hf:
                ver = hf.attrs.get("OMX_VERSION", OMX_VERSION)
                if isinstance(ver, bytes):
                    ver = ver.decode("utf-8")
                raw_shape = hf.attrs.get("SHAPE")
                shape = (int(raw_shape[0]), int(raw_shape[1])) if raw_shape is not None else None
                attrs = {
                    k: (v.decode("utf-8") if isinstance(v, bytes) else v.tolist() if hasattr(v, "tolist") else v)
                    for k, v in hf.attrs.items()
                    if k not in ("OMX_VERSION", "SHAPE")
                }
                obj = cls(shape=shape, omx_version=str(ver), attributes=attrs)
                if "data" in hf:
                    for name in hf["data"].keys():
                        ds = hf["data"][name]
                        m_attrs = {k: (v.decode("utf-8") if isinstance(v, bytes) else v) for k, v in ds.attrs.items()}
                        obj.add_matrix(name, ds[...], attrs=m_attrs)
                if "lookup" in hf:
                    for name in hf["lookup"].keys():
                        raw = hf["lookup"][name][...]
                        vals = [v.decode("utf-8") if isinstance(v, bytes) else v for v in raw.tolist()]
                        obj.add_lookup(name, vals)
                obj.backend_used = "hdf5"
                return obj

        with zipfile.ZipFile(path, "r") as zf:
            manifest = json.loads(zf.read("omx_manifest.json").decode("utf-8"))
            shape = tuple(int(x) for x in manifest["SHAPE"])
            obj = cls(
                shape=shape,
                omx_version=str(manifest.get("OMX_VERSION", OMX_VERSION)),
                attributes=manifest.get("attributes") or {},
            )
            for name, meta in (manifest.get("matrices") or {}).items():
                raw_npy = io.BytesIO(zf.read(f"data/{name}.npy"))
                arr = np.load(raw_npy, allow_pickle=False)
                obj.add_matrix(name, arr, attrs=meta.get("attrs") or {})
            for name, meta in (manifest.get("lookups") or {}).items():
                if f"lookup/{name}.npy" in zf.namelist():
                    raw_npy = io.BytesIO(zf.read(f"lookup/{name}.npy"))
                    vals = np.load(raw_npy, allow_pickle=False).tolist()
                else:
                    vals = json.loads(zf.read(f"lookup/{name}.json").decode("utf-8"))
                obj.add_lookup(name, vals)
            obj.backend_used = "zip-npy"
            return obj

    # ------------------------------------------------------------------ Conversions

    @classmethod
    def from_od_pairs(
        cls,
        pairs: list[dict[str, Any]],
        *,
        matrix_name: str = "trips",
        zones: list[Any] | None = None,
        lookup_name: str = "zone_id",
    ) -> "OMXFile":
        if zones is None:
            zset = set()
            for p in pairs:
                zset.add(_parse_zone_label(p["from_zone"]))
                zset.add(_parse_zone_label(p["to_zone"]))
            zones_sorted = sorted(zset, key=lambda z: (0, z) if isinstance(z, int) else (1, str(z)))
        else:
            zones_sorted = [_parse_zone_label(z) for z in zones]
        z_idx = {z: i for i, z in enumerate(zones_sorted)}
        n = len(zones_sorted)
        mat = np.zeros((n, n), dtype=np.float64)
        for p in pairs:
            oz = _parse_zone_label(p["from_zone"])
            dz = _parse_zone_label(p["to_zone"])
            if oz in z_idx and dz in z_idx:
                mat[z_idx[oz], z_idx[dz]] += float(p.get("trips", 0.0) or 0.0)
        omx = cls(shape=(n, n))
        omx.add_matrix(matrix_name, mat)
        omx.add_lookup(lookup_name, zones_sorted)
        return omx

    @classmethod
    def from_csv(
        cls,
        csv_path: str,
        *,
        matrix_name: str = "trips",
        lookup_name: str = "zone_id",
    ) -> "OMXFile":
        """Load either long-table (`from_zone,to_zone,trips`) or square matrix CSV into OMX."""
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
            rows = [r for r in csv.reader(fh) if any(c.strip() for c in r)]
        if not rows:
            raise ValueError(f"Empty OD CSV: {csv_path}")
        hdr = [c.strip().lower() for c in rows[0]]
        o_keys = ("from_zone", "from_node", "origin", "from", "o", "from_taz", "o_zone", "a_node", "init_node", "origin_zone_id")
        d_keys = ("to_zone", "to_node", "destination", "dest", "to", "d", "to_taz", "d_zone", "b_node", "term_node", "dest_zone_id")
        t_keys = ("trips", "demand", "flow", "volume", "value", "od", "count")
        oi = next((i for i, h in enumerate(hdr) if h in o_keys), None)
        di = next((i for i, h in enumerate(hdr) if h in d_keys), None)
        if oi is not None and di is not None:
            ti = next((i for i, h in enumerate(hdr) if h in t_keys), None)
            pairs = []
            for row in rows[1:]:
                if max(oi, di) >= len(row):
                    continue
                trips = float(row[ti]) if (ti is not None and ti < len(row) and row[ti].strip()) else 1.0
                pairs.append({
                    "from_zone": _parse_zone_label(row[oi]),
                    "to_zone": _parse_zone_label(row[di]),
                    "trips": trips,
                })
            if rows[1:] and not pairs:
                raise ValueError(f"od_zero_matched_demand: OD CSV {csv_path} had {len(rows) - 1} rows but 0 valid OD pairs parsed")
            return cls.from_od_pairs(pairs, matrix_name=matrix_name, lookup_name=lookup_name)

        # Square matrix CSV
        col_zones = [_parse_zone_label(c) for c in rows[0][1:]]
        row_zones = []
        mat_rows = []
        for row in rows[1:]:
            if not row or not row[0].strip():
                continue
            row_zones.append(_parse_zone_label(row[0]))
            vals = [float(row[j + 1]) if (j + 1 < len(row) and row[j + 1].strip()) else 0.0 for j in range(len(col_zones))]
            mat_rows.append(vals)
        mat = np.array(mat_rows, dtype=np.float64)
        omx = cls(shape=mat.shape)
        omx.add_matrix(matrix_name, mat)
        omx.add_lookup(lookup_name, row_zones if row_zones == col_zones else row_zones)
        if row_zones != col_zones:
            omx.add_lookup("col_zone_id", col_zones)
        return omx

    @classmethod
    def from_json(
        cls,
        json_path: str,
        *,
        matrix_name: str = "trips",
        lookup_name: str = "zone_id",
    ) -> "OMXFile":
        """Load JSON OD file (pair list, `{pairs:[...]}`, or `{zones:[...], matrix:[[...]]}`) into OMX."""
        with open(json_path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("matrix"), list):
            mat = np.asarray(data["matrix"], dtype=np.float64)
            zones = [_parse_zone_label(z) for z in (data.get("zones") or list(range(1, mat.shape[0] + 1)))]
            omx = cls(shape=mat.shape)
            omx.add_matrix(matrix_name, mat)
            omx.add_lookup(lookup_name, zones)
            return omx
        raw_pairs = data.get("pairs", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        pairs = []
        o_fields = ("from_zone", "from_node", "origin", "from", "o", "from_taz", "o_zone", "a_node", "init_node", "origin_zone_id")
        d_fields = ("to_zone", "to_node", "destination", "dest", "to", "d", "to_taz", "d_zone", "b_node", "term_node", "dest_zone_id")
        t_fields = ("trips", "demand", "flow", "volume", "value", "od", "count")
        for item in raw_pairs:
            if not isinstance(item, dict):
                continue
            oz = next((item[k] for k in o_fields if k in item and item[k] is not None), None)
            dz = next((item[k] for k in d_fields if k in item and item[k] is not None), None)
            if oz is None or dz is None:
                continue
            tr_val = next((item[k] for k in t_fields if k in item and item[k] is not None), 1.0)
            pairs.append({
                "from_zone": _parse_zone_label(oz),
                "to_zone": _parse_zone_label(dz),
                "trips": float(tr_val or 0.0),
            })
        if raw_pairs and not pairs:
            sample_keys = sorted(raw_pairs[0].keys()) if isinstance(raw_pairs[0], dict) else [type(raw_pairs[0]).__name__]
            raise ValueError(
                f"od_zero_matched_demand: OD JSON {json_path} contains {len(raw_pairs)} entries but 0 valid OD pairs "
                f"could be parsed (sample keys={sample_keys}); expected from_zone/to_zone or from_node/to_node"
            )
        return cls.from_od_pairs(pairs, matrix_name=matrix_name, lookup_name=lookup_name)

    def to_od_pairs(
        self,
        matrix_name: str | None = None,
        *,
        lookup_name: str | None = None,
        min_trips: float = 1e-9,
    ) -> tuple[list[dict[str, Any]], list[int | str]]:
        mat = self.get_matrix(matrix_name)
        zones = self.get_lookup(lookup_name)
        col_zones = self.lookups.get("col_zone_id", zones)
        nz_r, nz_c = np.nonzero(mat > min_trips)
        pairs = [
            {
                "from_zone": zones[int(i)],
                "to_zone": col_zones[int(j)],
                "trips": float(mat[int(i), int(j)]),
            }
            for i, j in zip(nz_r.tolist(), nz_c.tolist())
        ]
        return pairs, zones

    def to_csv(self, csv_path: str, *, matrix_name: str | None = None, long_format: bool = False) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(csv_path)) or ".", exist_ok=True)
        mat = self.get_matrix(matrix_name)
        zones = self.get_lookup()
        with open(csv_path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            if long_format:
                w.writerow(["from_zone", "to_zone", "trips"])
                pairs, _ = self.to_od_pairs(matrix_name)
                for p in pairs:
                    w.writerow([p["from_zone"], p["to_zone"], round(float(p["trips"]), 6)])
            else:
                w.writerow(["row"] + [str(z) for z in zones])
                for i, oz in enumerate(zones):
                    w.writerow([str(oz)] + [round(float(v), 6) for v in mat[i]])
        return os.path.abspath(csv_path)

    def summary(self) -> dict[str, Any]:
        stats = {}
        for name, arr in self.matrices.items():
            stats[name] = {
                "total": round(float(np.sum(arr)), 4),
                "nonzero": int(np.count_nonzero(arr > 0)),
                "max": round(float(np.max(arr)) if arr.size else 0.0, 4),
            }
        return {
            "omx_version": self.omx_version,
            "backend": self.backend_used,
            "shape": list(self.shape) if self.shape else None,
            "matrices": stats,
            "lookups": {k: len(v) for k, v in self.lookups.items()},
        }


def open_omx(path: str) -> OMXFile:
    return OMXFile.load(path)
