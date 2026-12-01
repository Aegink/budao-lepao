"""Bounded, local GeoJSON library for the console; no planning or device IO.

``selected_path`` is a trusted value from the console's saved configuration,
never a path taken from a GET/query parameter. All other reads are confined to
the two library directories. Imports preserve the original UTF-8 bytes and
review flag; accepting a draft is not an assertion that it is runnable.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile


MAX_MAP_BYTES = 1048576
MAX_FEATURES = 2048
MAX_VERTICES = 20000
MAX_RING_VERTICES = 512
MAX_POLYGON_RINGS = 32
MAX_MAPS = 256
MAX_DIRECTORY_ENTRIES = 4096
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_WGS84 = frozenset(("WGS-84", "WGS84", "WGS 84", "EPSG:4326", "CRS84", "OGC:CRS84",
                    "URN:OGC:DEF:CRS:EPSG::4326", "URN:OGC:DEF:CRS:OGC:1.3:CRS84"))
_HASH_NAME = re.compile(r"[0-9a-f]{64}\Z")


def _absolute(path):
    return Path(os.path.abspath(os.fspath(path)))


def _no_links(path, *, directory=False, missing=False):
    """Check every component, including Windows junction/reparse attributes."""
    path = _absolute(path)
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            if missing:
                return None
            raise
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
            raise ValueError("地图库不读取或写入符号链接、目录联接及重解析点")
        is_directory = component != path or directory
        if is_directory and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("地图库父路径不是目录：%s" % component)
    if not directory and not stat.S_ISREG(info.st_mode):
        raise ValueError("地图必须为普通 GeoJSON 文件")
    return info


def _read_map(path):
    path = _absolute(path)
    before = _no_links(path)
    if before.st_size > MAX_MAP_BYTES:
        raise ValueError("GeoJSON 地图不得超过 1 MiB")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(path), flags)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise ValueError("地图文件在读取前发生变化，请重试")
        payload = stream.read(MAX_MAP_BYTES + 1)
        after = os.fstat(stream.fileno())
    _no_links(path)
    if (len(payload) > MAX_MAP_BYTES or after.st_size > MAX_MAP_BYTES):
        raise ValueError("GeoJSON 地图不得超过 1 MiB")
    if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("地图文件在读取期间发生变化，请重试")
    return payload


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("GeoJSON 含重复 JSON 字段")
        result[key] = value
    return result


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("GeoJSON 数字必须有限")
    return result


def _invalid_constant(_value):
    raise ValueError("GeoJSON 不允许 NaN 或 Infinity")


def _json_depth(value, depth=0, budget=None):
    if budget is None:
        budget = [100000]
    budget[0] -= 1
    if depth > 32 or budget[0] < 0:
        raise ValueError("GeoJSON 嵌套或内容条目过多")
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError as exc:
            raise ValueError("GeoJSON 含无效 Unicode 字符") from exc
    elif isinstance(value, dict):
        for key, item in value.items():
            _json_depth(key, depth + 1, budget)
            _json_depth(item, depth + 1, budget)
    elif isinstance(value, list):
        for item in value:
            _json_depth(item, depth + 1, budget)


def _coordinate_system(container):
    # GeoJSON without a legacy CRS is WGS-84 longitude/latitude by default.
    label = container.get("coordinate_system")
    if label is not None and (not isinstance(label, str) or label.strip().upper() not in _WGS84):
        raise ValueError("地图坐标必须为 WGS-84；不能导入像素、GCJ-02 或 BD-09 坐标")
    crs = container.get("crs")
    if crs is not None:
        properties = crs.get("properties") if isinstance(crs, dict) else None
        name = properties.get("name") if isinstance(properties, dict) else None
        if (not isinstance(crs, dict) or crs.get("type") != "name" or not isinstance(name, str)
                or name.strip().upper() not in _WGS84):
            raise ValueError("GeoJSON CRS 必须明确为 WGS-84 经纬度")


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _position(point, vertices):
    if (not isinstance(point, list) or not 2 <= len(point) <= 3
            or any(not _finite_number(value) for value in point)
            or not -180 <= point[0] <= 180 or not -85 <= point[1] <= 85):
        raise ValueError("地图坐标须为有限的 [经度, 纬度]；经度 -180～180、规划纬度 -85～85")
    vertices[0] += 1
    if vertices[0] > MAX_VERTICES:
        raise ValueError("地图顶点不得超过 %d 个" % MAX_VERTICES)


def _polygon(coordinates, vertices):
    if not isinstance(coordinates, list) or not 1 <= len(coordinates) <= MAX_POLYGON_RINGS:
        raise ValueError("Polygon 必须包含外环，且环数不得超过 %d" % MAX_POLYGON_RINGS)
    for ring in coordinates:
        if not isinstance(ring, list) or not 4 <= len(ring) <= MAX_RING_VERTICES:
            raise ValueError("Polygon 每个闭合环须有 4～%d 个顶点" % MAX_RING_VERTICES)
        for point in ring:
            _position(point, vertices)
        if ring[0][:2] != ring[-1][:2]:
            raise ValueError("Polygon 环必须首尾闭合")


def _validate(payload):
    if not payload or len(payload) > MAX_MAP_BYTES:
        raise ValueError("请导入非空且不超过 1 MiB 的 UTF-8 GeoJSON 地图")
    try:
        data = json.loads(payload.decode("utf-8-sig"), object_pairs_hook=_unique_object,
                          parse_float=_finite_float, parse_constant=_invalid_constant)
        _json_depth(data)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("文件不是有效 UTF-8 GeoJSON：%s" % exc) from exc
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        raise ValueError("地图必须为 GeoJSON FeatureCollection；图片和五点校准 JSON 不能导入")
    metadata = data.get("properties")
    if (not isinstance(metadata, dict) or type(metadata.get("reviewed")) is not bool
            or any(not isinstance(metadata.get(key), str) or not metadata[key].strip()
                   for key in ("source", "attribution", "provenance"))):
        raise ValueError("地图顶层 properties 须包含 source、attribution、provenance 和布尔 reviewed")
    _coordinate_system(data)
    _coordinate_system(metadata)
    features = data.get("features")
    if not isinstance(features, list) or not 1 <= len(features) <= MAX_FEATURES:
        raise ValueError("地图须包含 1～%d 个 Feature" % MAX_FEATURES)
    boundary = None
    obstacles, roads, vertices = [], [], [0]
    for feature in features:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError("地图 features 中每项必须为 Feature")
        properties, geometry = feature.get("properties"), feature.get("geometry")
        if not isinstance(properties, dict) or not isinstance(geometry, dict):
            raise ValueError("地图 Feature 缺少 properties 或 geometry")
        for container in (feature, properties, geometry):
            _coordinate_system(container)
        kind, shape = properties.get("kind"), geometry.get("type")
        coordinates = geometry.get("coordinates")
        if kind in ("campus_boundary", "building", "obstacle"):
            if shape != "Polygon":
                raise ValueError("校园边界、建筑和障碍必须为 Polygon")
            _polygon(coordinates, vertices)
            if kind == "campus_boundary":
                if boundary is not None:
                    raise ValueError("地图必须恰好包含一个 Polygon campus_boundary")
                boundary = coordinates
            else:
                obstacles.append(coordinates)
        elif kind == "road":
            if shape != "LineString" or not isinstance(coordinates, list) or len(coordinates) < 2:
                raise ValueError("道路必须为至少两个顶点的 LineString")
            if (properties.get("bridge") not in (None, False, "no", "false", 0)
                    or properties.get("tunnel") not in (None, False, "no", "false", 0)
                    or properties.get("layer", 0) not in (0, "0")
                    or properties.get("level", 0) not in (0, "0")):
                raise ValueError("当前地图不支持桥梁、隧道或不同楼层的立体道路")
            for point in coordinates:
                _position(point, vertices)
            if all(point[:2] == coordinates[0][:2] for point in coordinates):
                raise ValueError("道路线段不能全部重合为一个点")
            roads.append(coordinates)
        else:
            raise ValueError("kind 仅支持 campus_boundary、road、building 或 obstacle")
    if boundary is None or not roads:
        raise ValueError("地图须有一个 Polygon 校园边界和至少一条道路")
    # Reuse the planner's pure geometry validation, not route planning. This
    # catches self-intersections/zero-area rings and its 20-km local limit while
    # keeping false review flags and arbitrary descriptive properties intact.
    from campus_road_planner import RoadSafety
    RoadSafety((boundary[0][0][1], boundary[0][0][0]),
               {"campus_boundary": boundary, "obstacles": obstacles, "roads": roads})
    return metadata


def _entry(path, displayed_path, source, metadata):
    name = metadata.get("name")
    if not isinstance(name, str) or not name.strip():
        name = ("导入地图 " + path.stem[:12]
                if source == "imported" and _HASH_NAME.fullmatch(path.stem) else path.stem)
    return {"path": displayed_path, "name": " ".join(name.split())[:160],
            "reviewed": metadata["reviewed"], "source": source}


def _identity(path):
    return os.path.normcase(str(_absolute(path)))


def list_maps(project_dir, selected_path=None):
    """List safe library files, plus an optional server-saved custom path.

    The caller must obtain selected_path from its saved config, not the request.
    Preserve that exact string so selection matches existing absolute/backslash
    config values. Invalid files are omitted; no directories/files are created.
    """
    root = _absolute(project_dir)
    _no_links(root, directory=True)
    result, seen = [], {}
    for relative, source in (("data", "local"), (".webui/maps", "imported")):
        directory = root / relative
        try:
            _no_links(directory, directory=True)
            candidates = []
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_DIRECTORY_ENTRIES:
                        break
                    if entry.name.lower().endswith(".geojson"):
                        candidates.append(directory / entry.name)
            for path in sorted(candidates, key=lambda item: (item.name.casefold(), item.name)):
                if len(result) >= MAX_MAPS:
                    break
                try:
                    metadata = _validate(_read_map(path))
                    kind = "example" if relative == "data" and path.name == "campus-example.geojson" else source
                    seen[_identity(path)] = len(result)
                    result.append(_entry(path, path.relative_to(root).as_posix(), kind, metadata))
                except (OSError, ValueError, TypeError, OverflowError, RecursionError):
                    continue
        except (OSError, ValueError):
            continue
    if (isinstance(selected_path, str) and selected_path.strip() and len(selected_path) <= 4096
            and not any(char in selected_path for char in ("\0", "\r", "\n"))
            and not selected_path.startswith(("\\\\", "//"))):
        selected = Path(selected_path.replace("\\", os.sep))
        if selected.suffix.casefold() in (".geojson", ".json"):
            path = _absolute(selected if selected.is_absolute() else root / selected)
            index = seen.get(_identity(path))
            if index is not None:
                result[index] = dict(result[index], path=selected_path)
            else:
                try:
                    metadata = _validate(_read_map(path))
                    result.append(_entry(path, selected_path, "local", metadata))
                except (OSError, ValueError, TypeError, OverflowError, RecursionError):
                    pass
    return result


def import_map(project_dir, filename, text):
    """Validate and atomically import by content hash, without overwriting.

    Original filename is validated but never used as a filesystem path. Exact
    repeated content returns the existing entry, including across processes.
    """
    if (not isinstance(filename, str) or not filename.strip() or len(filename) > 255
            or any(char in filename for char in ("/", "\\", ":", "\0", "\r", "\n"))
            or Path(filename).suffix.casefold() not in (".geojson", ".json")):
        raise ValueError("请选择文件名有效的 .geojson 或 GeoJSON 格式 .json 地图文件")
    if not isinstance(text, str) or len(text) > MAX_MAP_BYTES:
        raise ValueError("地图正文必须为不超过 1 MiB 的 UTF-8 文本")
    try:
        payload = text.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("地图正文不是有效 UTF-8 文本") from exc
    metadata = _validate(payload)
    root = _absolute(project_dir)
    _no_links(root, directory=True)
    directory = root
    for component in (".webui", "maps"):
        directory = directory / component
        _no_links(directory, directory=True, missing=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        _no_links(directory, directory=True)
    target = directory / (hashlib.sha256(payload).hexdigest() + ".geojson")
    displayed = target.relative_to(root).as_posix()
    try:
        existing = _read_map(target)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if existing != payload:
            raise ValueError("同名导入文件内容不一致，原文件未覆盖")
        return _entry(target, displayed, "imported", metadata)
    if len(list_maps(root, None)) >= MAX_MAPS:
        raise ValueError("本机地图库已达到 %d 个文件上限，请先整理地图文件" % MAX_MAPS)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".map-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _no_links(directory, directory=True)
        try:
            if os.name == "nt":
                os.rename(temporary, target)  # Windows rename never replaces an existing destination.
            else:
                os.link(temporary, target)  # Atomic creation without POSIX rename's overwrite behavior.
        except FileExistsError:
            if _read_map(target) != payload:
                raise ValueError("同名导入文件内容不一致，原文件未覆盖")
        _no_links(target)
        return _entry(target, displayed, "imported", metadata)
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
