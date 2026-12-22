# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Admit a Site against the selected content's interface before any operation.

Admission checks the settings that the content lists or renamed, in each file
of the Site, and requires the Site to list the feature of every listed setting
that content without the feature would treat differently. The admitted Site
keeps the names its files wrote. Each consumer reads a renamed parameter under
its new name through a view computed from the Site and the interface. Once
templates compile, a Site key close to a declared setting warns as a likely
misspelling. The rules name no content. Their examples come from the interface
document.
"""

from __future__ import annotations

import copy
import json
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PosixPath, WindowsPath
from types import MemberDescriptorType
from typing import Any

from siteops import name_matching
from siteops.content_interface import ContentInterface, RenamedSitePath, site_path_segments
from siteops.diagnostics import ContentDiagnostic, ContentError
from siteops.models import (
    SITE_TOO_LARGE,
    SITE_VALUE_ABSENT,
    Site,
    SiteLayer,
    read_site_value,
    site_containers,
    value_digest,
)
from siteops.workspace_compatibility import (
    FEATURE_NAME_GUIDANCE,
    MAX_REQUIRED_FEATURES,
    SUPPORTED_FEATURES,
    engine_feature_advice,
    feature_suggestion,
    is_content_feature,
    is_feature_name,
)

_KINDS = {bool: ("a boolean", "true or false", "Write true or false without quotes."),
          str: ("a string", "a string", "Quote the value."),
          int: ("a whole number", "a whole number", "Write a whole number without quotes.")}


@dataclass(frozen=True)
class Admission:
    """The outcome of admitting one Site.

    `copy` is the private copy that admission read, refused or not, or None
    when admission refused the Site before it took the copy. A caller that
    still checks a refused Site reads this copy, never the Site it passed.
    `renamed` holds one local warning for each renamed setting the Site uses.
    `needed` lists the features the Site must add for the settings it uses.
    """

    copy: Site | None
    diagnostics: tuple[ContentDiagnostic, ...] = ()
    renamed: tuple[str, ...] = ()
    needed: tuple[str, ...] = ()

    @property
    def site(self) -> Site | None:
        """The admitted Site, or None when a diagnostic refuses it."""
        return None if self.diagnostics else self.copy


def feature_diagnostics(site: Site, provided: frozenset[str]) -> tuple[ContentDiagnostic, ...]:
    """Refuse each feature a Site needs that neither this engine nor the selected content provides.

    Loading already refuses a malformed list and an engine feature this
    engine lacks, naming the file. A Site built in Python reaches this check
    without loading, so it repeats both.
    """
    diagnostics = []
    # Each name once. Any other item is kept as it is, with no comparison that could read into it, and is
    # refused below as an invalid name.
    features: list[Any] = []
    seen: set[str] = set()
    for feature in site.required_features:
        if isinstance(feature, str):
            if feature in seen:
                continue
            seen.add(feature)
        features.append(feature)
    if len(features) > MAX_REQUIRED_FEATURES:
        diagnostics.append(ContentDiagnostic(
            "content.invalid-type", f"Site '{site.name}' lists more than 64 features. List at most 64.",
            "site", "requiredFeatures",
        ))
    for feature in features:
        if not is_feature_name(feature):
            shown = repr(feature) if isinstance(feature, str) and len(feature) <= 160 else "of another type"
            diagnostics.append(ContentDiagnostic(
                "content.invalid-type",
                f"Site '{site.name}' lists an invalid feature name, {shown}. {FEATURE_NAME_GUIDANCE}",
                "site", "requiredFeatures",
            ))
        elif is_content_feature(feature):
            if feature not in provided:
                diagnostics.append(ContentDiagnostic(
                    "content.site-feature-unsupported",
                    f"Site '{site.name}' needs {feature}, which the selected content does not provide."
                    f"{feature_suggestion(feature, provided)} The refusal keeps content that cannot honor the "
                    "Site's settings from ignoring them. Select a content release that provides it with "
                    "`siteops project pin` or `--source`, or update the local workspace. Remove a feature only "
                    "together with the settings that need it.",
                    "site",
                ))
        elif feature not in SUPPORTED_FEATURES:
            diagnostics.append(ContentDiagnostic(
                "content.site-feature-unsupported",
                f"Site '{site.name}' needs {feature}, which this Site Ops engine does not provide."
                f"{engine_feature_advice([feature])}",
                "site",
            ))
    return tuple(diagnostics)


def _containers(data: Any) -> dict[str, Any]:
    """Return the labels, parameters and properties that one file sets, read in that file's shape.

    A container the file leaves out is missing, so it neither sets nor clears anything. The merge
    replaces a mapping that a later file sets to anything else, `null` included, so a nested file
    whose `spec` or `metadata` is not a mapping clears the containers under it.
    """
    if not isinstance(data, dict):
        return {}
    # A file carries `spec` or `metadata` only in the nested shape, since loading refuses a Site that
    # mixes the shapes, so an overlay that sets only one of them is still read in the nested shape.
    if "spec" in data or "metadata" in data:
        found: dict[str, Any] = {}
        if "spec" in data:
            for key in ("parameters", "properties"):
                if not isinstance(data["spec"], dict):
                    found[key] = None
                elif key in data["spec"]:
                    found[key] = data["spec"][key]
        if "metadata" in data:
            if not isinstance(data["metadata"], dict):
                found["labels"] = None
            elif "labels" in data["metadata"]:
                found["labels"] = data["metadata"]["labels"]
        return found
    return {key: data[key] for key in ("labels", "parameters", "properties") if key in data}


def cleared_labels_warnings(layers: Iterable[SiteLayer]) -> tuple[str, ...]:
    """Return a local warning for each file whose bare `labels:` clears the labels that earlier files set.

    `labels:` with no value reads as an empty mapping, which merges, except
    in a nested file without a `spec` mapping, where v1.0.0b7 reads it as
    null, which replaces what earlier files set.
    """
    warnings = []
    setters: list[str] = []
    for layer in layers:
        labels = _containers(layer.data).get("labels", {})
        if isinstance(labels, dict):
            if labels:
                setters.append(layer.origin)
            continue
        if setters and labels is None and isinstance(layer.data.get("metadata"), dict):
            warnings.append(
                f"{layer.origin} writes `labels:` with no value under `metadata` and has no `spec` mapping, so it "
                f"clears the labels that {_files(setters)} set. Add `spec: {{}}` to keep them, or remove `labels:`."
            )
        setters = []
    return tuple(warnings)


def _same(first: Any, second: Any) -> bool:
    """Compare two values by type as well as value, so `true` never equals 1."""
    return first is second or (type(first) is type(second) and first == second)


def _merged(files: list[dict[str, Any]], segments: tuple[str, ...]) -> tuple[Any, int | None]:
    """Return the value that merging the files in order leaves at a Site path, and the last file that set it.

    As in the Site merge, a mapping that a file sets there merges key by key,
    at any depth, into a mapping that earlier files set, and any other value,
    `null` included, replaces what earlier files set. A file that sets a key
    above the path to anything but a mapping removes what earlier files set
    under it.
    """
    value: Any = SITE_VALUE_ABSENT
    writer: int | None = None
    for index, containers in enumerate(files):
        node: Any = containers
        for depth, part in enumerate(segments, 1):
            if part not in node:
                break
            node = node[part]
            if depth == len(segments):
                value, writer = _merged_over(value, node), index
            elif not isinstance(node, dict):
                value, writer = SITE_VALUE_ABSENT, None
                break
    return value, writer


def _merged_over(earlier: Any, later: Any) -> Any:
    """Return what the Site merge leaves when a later file sets a value over an earlier one, sharing its values."""
    if not (isinstance(earlier, dict) and isinstance(later, dict)):
        return later
    merged = dict(earlier)
    for key, item in later.items():
        merged[key] = _merged_over(merged[key], item) if key in merged else item
    return merged


def _agrees(replayed: Any, actual: Any, whole: bool) -> bool:
    """Whether a replayed value matches the Site's.

    At a setting's own path, `whole`, admission reads all of the value, so it
    must be the same value, compared by its value form, type for type
    and in order. Above the path, admission reads only whether a mapping
    leads to the setting, so any mapping matches a mapping there, and a
    change to a key that admission does not read keeps the Site's files.
    Any other value there must be the same value.
    """
    if not whole and (isinstance(replayed, dict) or isinstance(actual, dict)):
        return isinstance(replayed, dict) and isinstance(actual, dict)
    return value_digest(replayed) == value_digest(actual)


def _templated(node: Any) -> frozenset[str]:
    """Return the names in a mapping that carry a template, which deployment resolves later."""
    if not isinstance(node, dict):
        return frozenset()
    return frozenset(key for key in node if isinstance(key, str) and "{{" in key)


def _merged_templated(files: list[dict[str, Any]], mapping: tuple[str, ...]) -> frozenset[str]:
    """Return the templated names that merging the files in order leaves in a mapping.

    As in the Site merge, a file that sets the mapping, or a key above it, to
    anything but a mapping removes what earlier files set in it.
    """
    names: frozenset[str] = frozenset()
    for containers in files:
        node: Any = containers
        for part in mapping:
            if part not in node:
                break
            node = node[part]
            if not isinstance(node, dict):
                names = frozenset()
                break
        else:
            names |= _templated(node)
    return names


def private_site_copy(site: Site) -> Site:
    """Return a private copy of a Site and each file it merged, with the names its files wrote.

    The copy holds each mapping and list once at each path, so a write at
    one path never reaches another path that YAML aliases or Python
    references made share it. Every field is copied as a plain value, so no
    later check runs code of the caller's own classes. Admission and the plan
    each take one before they read a Site that a caller passes.

    Raises:
        ContentError: `content.site-too-large`, when the Site, a file it
            merged or its `requiredFeatures`, holds more than 100,000 values,
            counting each use of a YAML alias, nests more than 100 levels
            deep, or holds a value that contains itself, and
            `content.invalid-type` when it holds a key or value of a type
            that no Site file can hold, or when the object is not a `Site`,
            does not store a field of one, or carries file layers that
            loading did not build.
    """
    stored = _stored_fields(site)
    name = bounded_site_value(stored["name"], "The name of a Site")
    owner = f"Site '{name}'"
    files = stored["_layers"]
    if type(files) is not tuple or not all(
        type(layer) is SiteLayer
        and (layer.path is None or type(layer.path) is PosixPath or type(layer.path) is WindowsPath)
        for layer in files
    ):
        raise ContentError(
            f"{owner} carries file layers in a form that Site Ops does not build. Load the Site again, or build it "
            "without `_layers`.", code="content.invalid-type", subject="site",
        )
    target = bounded_site_value(
        {key: stored[key] for key in ("subscription", "resource_group", "location")}, owner,
    )
    containers = bounded_site_value({key: stored[key] for key in ("labels", "parameters", "properties")}, owner)
    features = _plain_features(stored["required_features"], owner)
    layers = []
    for layer in files:
        origin = bounded_site_value(layer.origin, owner)
        layers.append(SiteLayer(
            origin, bounded_site_value(layer.data, origin, layer.path), _plain_features(layer.features, origin),
            layer.path,
        ))
    return Site(name=name, **target, **containers, required_features=features, _layers=tuple(layers))


def _stored_fields(site: Any) -> dict[str, Any]:
    """Return what an instance of `Site`, or of a subclass, stores in each field that `Site` declares.

    A subclass keeps a field in the instance's `__dict__` or, as a dataclass
    with `slots=True` does, in a slot. Both are read past the subclass's own
    attributes, so none of its code runs. A Site that stores no `_layers`,
    which only loading sets, has none.
    """
    kind = type(site)
    if not issubclass(kind, Site):
        raise ContentError(
            f"A Site passed from Python is of type {_type_name(site)}. Pass a `siteops.models.Site`.",
            code="content.invalid-type", subject="site",
        )
    slots: dict[str, Any] = {}
    for owner in reversed(type.__dict__["__mro__"].__get__(kind)):
        members = type.__dict__["__dict__"].__get__(owner)
        slots.update((name, member) for name, member in members.items() if type(member) is MemberDescriptorType)
    values = Site.__dict__["__dict__"].__get__(site)
    stored = {}
    for item in fields(Site):
        try:
            stored[item.name] = slots[item.name].__get__(site) if item.name in slots else dict.__getitem__(
                values, item.name)
        except (AttributeError, KeyError):
            if item.name == "_layers":
                stored[item.name] = ()
                continue
            raise ContentError(
                f"A Site passed from Python, of type {_type_name(site)}, does not store its `{item.name}`. Pass a "
                "`siteops.models.Site` built with the value.", code="content.invalid-type", subject="site",
            ) from None
    return stored


def _plain_features(features: Any, owner: str) -> tuple[Any, ...]:
    """Return a private copy of required features, each checked later as a feature name."""
    plain = bounded_site_value(features, owner)
    if not isinstance(plain, (tuple, list, set)):
        raise ContentError(
            f"{owner} holds required features of type {_type_name(plain)}. Use a tuple of feature names.",
            code="content.invalid-type", subject="site",
        )
    return tuple(plain)


# Far above the values any Site holds, so a value that YAML aliases repeat
# many times over is refused rather than copied without end.
_MAX_SITE_VALUES = 100_000
# Far deeper than any Site nests, as for a parameter file, and shallow enough
# that the walk and every later step that recurses into a value stay well
# within Python's recursion limit.
_MAX_SITE_DEPTH = 100
# The types the Site loaders build, and so the only ones a Site holds: what the
# YAML loader's constructors build, which a test derives from its constructor
# table, and of which the JSON loaders for answer and parameter files build a
# subset. A mapping, a list, the tuples that !!pairs and !!omap hold and the
# set that !!set loads are walked, so each member counts toward the limits. A
# subclass of one of these types, such as OrderedDict or a string enum, is
# read as that type, except a collection that `_own_reader` finds.
_SITE_COLLECTIONS = (dict, list, tuple, set)
_SITE_SCALARS = (type(None), bool, int, float, str, bytes, date, datetime)
# The scalars returned as they are, by identity, since a metaclass can say that its type equals one of them. A
# date and time is rebuilt, since its time zone can hold values of the caller's own classes.
_KEPT_SCALARS = frozenset(id(kind) for kind in _SITE_SCALARS if kind is not datetime)
_SITE_FORMS = "mappings, lists, tuples, sets, strings, numbers, booleans, null, dates or bytes"
_UNSUPPORTED = object()
# For each collection type, the methods that read its members, and how to copy what they give to a plain one.
# `set(value)` would copy what the base type stores rather than what `__iter__` gives.
_READERS = {
    dict: (("__iter__", "__getitem__", "__contains__", "get", "items", "keys", "values"),
           "mapping", "dict(value.items())"),
    list: (("__iter__", "__getitem__", "__contains__"), "list", "list(value)"),
    tuple: (("__iter__", "__getitem__", "__contains__"), "tuple", "tuple(value)"),
    set: (("__iter__", "__contains__"), "set", "set(iter(value))"),
}


def _own_reader(kind: type, base: type, methods: tuple[str, ...]) -> str | None:
    """Return the first of `methods` that a collection class does not take from `base` or OrderedDict, or None.

    A class with its own can give members that it does not store, which a
    copy of the stored ones would leave out. The classes are compared by
    identity and read through `type`, so no code of theirs runs.
    """
    owners = [(owner, type.__dict__["__dict__"].__get__(owner)) for owner in type.__dict__["__mro__"].__get__(kind)]
    for method in methods:
        owner = next(owner for owner, members in owners if method in members)
        if owner is not base and owner is not OrderedDict:
            return method
    return None


def _type_name(node: Any) -> str:
    """Return the name of a value's type, without a `__name__` that its metaclass defines."""
    return str.__str__(type.__dict__["__name__"].__get__(type(node)))


def _plain_zone(zone: Any) -> Any:
    """Return a fixed offset, or none, as the YAML loader builds it, or `_UNSUPPORTED` for another time zone."""
    if zone is None:
        return None
    if type(zone) is not timezone:
        return _UNSUPPORTED
    offset = timezone.utcoffset(zone, None)
    parts = ("days", "seconds", "microseconds")
    return timezone(timedelta(*(getattr(timedelta, part).__get__(offset) for part in parts)))


def _plain_scalar(node: Any) -> Any:
    """Return a scalar that the Site loaders build, as its own type, or `_UNSUPPORTED` for any other value.

    A subclass is read through its base type's own methods, so no override
    runs and a `(str, Enum)` member gives its value. A date and time keeps
    only a fixed offset, the one time zone that YAML builds. The type is
    read with `type()`, never `isinstance`, which an object's `__class__`
    can claim.
    """
    kind = type(node)
    if id(kind) in _KEPT_SCALARS:
        return node
    if issubclass(kind, datetime):
        zone = _plain_zone(datetime.tzinfo.__get__(node))
        if zone is _UNSUPPORTED:
            return _UNSUPPORTED
        parts = (getattr(datetime, part).__get__(node)
                 for part in ("year", "month", "day", "hour", "minute", "second", "microsecond"))
        return datetime(*parts, zone, fold=datetime.fold.__get__(node))
    if issubclass(kind, date):
        return date(date.year.__get__(node), date.month.__get__(node), date.day.__get__(node))
    if issubclass(kind, str):
        return str.__str__(node)
    if issubclass(kind, int):
        return int.__int__(node)
    if issubclass(kind, float):
        return float.__float__(node)
    if issubclass(kind, bytes):
        return bytes.__getitem__(node, slice(None))
    return _UNSUPPORTED


def bounded_site_value(value: Any, owner: str, source: Path | None = None) -> Any:
    """Copy a value so that each collection in it sits at one path, holding only what a Site file can hold.

    Loading reads each Site file through this before any merge, provenance
    walk or listing reads it, and admission and the plan read a Site and
    its files through it again, since a Site built in Python was never
    loaded. Each key and value is one of the types the Site loaders build,
    and a subclass of one is copied as that type. A collection subclass that
    reads its members its own way is refused, since the copy reads what the
    base type stores. A mapping key that is a tuple is read as a value is, and
    any other key keeps its value.

    Raises:
        ContentError: `content.site-too-large`, naming `owner`, when the value
            holds more than 100,000 values, counting each use of a YAML alias,
            nests more than 100 collections deep, or holds a mapping or list
            that contains itself. `content.invalid-type` when it holds a key
            or value of another type, a collection whose class reads its
            members its own way or whose members cannot be read, or keys or
            set members that are equal, or cannot be hashed, once copied. The walk checks the depth before it reads
            into a collection, so it never recurses past that depth.
    """
    count = 0
    # The collections on the path from the top to the node being read. A collection is on it only while the
    # walk reads inside it, so one that YAML aliases repeat elsewhere is read and counted at each use, and one
    # that holds itself is found on the path. Adding on entry and removing on exit costs the same at any depth.
    path: set[int] = set()

    def refused(detail: str, code: str = SITE_TOO_LARGE) -> ContentError:
        return ContentError(f"{owner} {detail}", code=code, subject="site", source=source)

    def unsupported(node: Any, role: str) -> ContentError:
        kind = _type_name(node)
        if issubclass(type(node), datetime):
            kind = f"{kind} with a {_type_name(datetime.tzinfo.__get__(node))} time zone"
        return refused(f"holds a {role} of type {kind}, which no Site file can hold. Use {_SITE_FORMS}.",
                       "content.invalid-type")

    def members(node: Any, read: Callable[[Any], Iterable[Any]]) -> Iterator[Any]:
        """A collection's members, as a method of its base type gives them.

        Reading an OrderedDict hashes its keys, which can run the caller's code, and a mapping that another
        thread changes stops its own iteration.
        """
        try:
            yield from read(node)
        except MemoryError:
            raise
        except Exception as error:
            raise refused(
                f"holds a {_type_name(node)} whose members cannot be read. Write it as a plain mapping, list, "
                "tuple or set.", "content.invalid-type",
            ) from error

    def key_of(key: Any) -> Any:
        plain = _plain_scalar(key)
        if plain is not _UNSUPPORTED:
            return plain
        if issubclass(type(key), tuple):
            return copied(key)
        raise unsupported(key, "mapping key")

    def unhashable() -> ContentError:
        return refused("holds a mapping key or set member that is or holds a mapping, list or set once read as the "
                       "types a Site file holds. Use text, a number or a tuple of them.", "content.invalid-type")

    def distinct(read: int, kept: int) -> None:
        if kept != read:
            raise refused("holds two mapping keys or set members that are equal once read as the types a Site file "
                          "holds. Keep one of them.", "content.invalid-type")

    def copied(node: Any) -> Any:
        nonlocal count
        count += 1
        if count > _MAX_SITE_VALUES:
            raise refused(
                f"holds more than {_MAX_SITE_VALUES:,} values, counting each use of a YAML alias. Write "
                "repeated values with fewer aliases."
            )
        plain = _plain_scalar(node)
        if plain is not _UNSUPPORTED:
            return plain
        kind = type(node)
        base = next((base for base in _SITE_COLLECTIONS if issubclass(kind, base)), None)
        if base is None:
            raise unsupported(node, "value")
        methods, plain_kind, form = _READERS[base]
        own = None if kind is base else _own_reader(kind, base, methods)
        if own is not None:
            raise refused(
                f"holds a {_type_name(node)}, which reads its members through its own `{own}`. Pass a plain "
                f"{plain_kind} that holds them, such as `{form}`.", "content.invalid-type",
            )
        if id(node) in path:
            raise refused(
                "holds a mapping or list that contains itself. Remove the YAML alias that refers back to it."
            )
        if len(path) >= _MAX_SITE_DEPTH:
            raise refused(f"holds a value that nests more than {_MAX_SITE_DEPTH} levels deep. Write it with fewer levels.")
        path.add(id(node))
        try:
            if base is dict:
                mapping: dict[Any, Any] = {}
                read = 0
                for key, item in members(node, OrderedDict.items if issubclass(kind, OrderedDict) else dict.items):
                    read += 1
                    value, plain_key = copied(item), key_of(key)
                    try:
                        mapping[plain_key] = value
                    except TypeError:
                        raise unhashable() from None
                distinct(read, len(mapping))
                return mapping
            if base is list:
                return [copied(item) for item in members(node, list.__iter__)]
            if base is tuple:
                return tuple([copied(item) for item in members(node, tuple.__iter__)])
            items = [copied(item) for item in members(node, set.__iter__)]
            try:
                unique = set(items)
            except TypeError:
                raise unhashable() from None
            distinct(len(items), len(unique))
            return unique
        finally:
            path.discard(id(node))

    return copied(value)


def _layers(
    site: Site, paths: list[tuple[str, ...]], named: list[tuple[str, ...]],
) -> tuple[tuple[SiteLayer, ...], list[dict[str, Any]]]:
    """Return the layers that describe the Site's values for every path admission reads, with their containers.

    Replaying the merge of the Site's files must give the Site's whole value
    at each path, type for type, the Site's value, or a mapping where it holds
    one, at each key above it, and the templated names in each mapping of
    `named`. A Site built in Python, or one whose values a caller changed
    there after it loaded, is read as one layer of its own values, since its
    files no longer say what it holds. A change elsewhere keeps the files.
    """
    if site._layers:
        files = [_containers(layer.data) for layer in site._layers]
        merged = site_containers(site)
        if all(
            _agrees(
                _merged(files, segments[:depth])[0], read_site_value(merged, segments[:depth]), depth == len(segments),
            )
            for segments in paths for depth in range(2, len(segments) + 1)
        ) and all(
            _merged_templated(files, mapping) == _templated(read_site_value(merged, mapping)) for mapping in named
        ):
            return site._layers, files
    own = SiteLayer(f"Site '{site.name}'", site_containers(site), site.required_features)
    return (own,), [_containers(own.data)]


def _files(origins: list[str]) -> str:
    return origins[0] if len(origins) == 1 else ", ".join(origins[:-1]) + " and " + origins[-1]


def _renamed_warning(
    layers: list[SiteLayer], item: RenamedSitePath, value: Any, listing: tuple[str, Any] | None,
    features: tuple[str, ...],
) -> str:
    """The local warning for a renamed setting, with when to rename it and what the rename takes.

    The old name keeps its released meaning for any value, while the new name
    takes the listed type and, for a value other than its neutral one, the
    feature. Content from before the rename reads only the old name, and an
    engine from before the feature refuses a Site that lists it, so the advice
    waits for every pipeline that reads the file, or the Site when it has no
    file. Advice that renames the value as it stands would lead to a refusal.
    """
    several = len(layers) > 1
    text = (
        f"{_files([layer.origin for layer in layers])} {'set' if several else 'sets'} {item.path}, renamed "
        f"{item.replacement}. The old name still works, and content from before the rename reads only it."
    )
    where = "that Site" if any(layer.path is None for layer in layers) else "those files" if several else "that file"
    its = "their" if where == "those files" else "its"
    content = f"Once every pipeline that reads {where} uses content with the new name"
    # An engine from before Site features refuses a Site that lists one, whatever its content.
    engine = f"{content} and Site Ops v1.0.0b8 or later"
    place = f"in {where}"
    if listing is None:
        return f"{text} {content}, use the new name {place}."
    feature, neutral = listing
    adds = feature not in features
    if type(value) is not type(neutral):
        phrase = _KINDS[type(neutral)][1]
        needs = f", adding {feature} to {its} requiredFeatures for any value but {json.dumps(neutral)}" if adds else ""
        return (f"{text} The new name takes {phrase}. {engine if adds else content}, set {phrase} under the new "
                f"name in {where}{needs}, or remove the setting.")
    if _same(value, neutral) or not adds:
        return f"{text} {content}, use the new name {place}."
    return f"{text} {engine}, use the new name {place}, and add {feature} to {its} requiredFeatures."


def admit_site(site: Site, interface: ContentInterface, provided: frozenset[str]) -> Admission:
    """Apply the content interface to one Site, in the order the rules depend on.

    1. A file that sets a renamed parameter under both names is refused, even
       with equal values. So is a file that names a parameter with a
       template in a mapping that holds, or leads to, a listed or renamed
       setting, since deployment resolves it later and every other rule
       reads it as written.
    2. A listed setting set to null or to a type other than its neutral
       value's is refused in the file that sets it, and so is a key above a
       listed setting set to anything but a mapping or null. Renamed settings
       keep their released meaning for every value, so neither check reads
       them.
    3. For each renamed parameter, the last file whose value survives the
       merge under either name gives the value. The admitted Site is a
       private copy that keeps the names its files wrote, and
       `carried_site` reads it with each renamed parameter under its new
       name.
    4. Every listed feature is an engine feature or one the content provides.
    5. A listed setting whose value differs from what content without its
       feature would use needs that feature. Content without it reads the
       renamed setting as written and leaves the others at their neutral
       values, so a Site that means the same to both stays usable on both.
    """
    site = private_site_copy(site)
    diagnostics = list(feature_diagnostics(site, provided))
    listed = interface.listed_paths
    if not listed and not interface.renamed:
        return Admission(site, tuple(diagnostics))
    segments = _segments(interface)
    named = _named(segments)
    layers, files = _layers(site, list(segments.values()), named)

    refused = False
    for layer, containers in zip(layers, files):
        for mapping in named:
            node = read_site_value(containers, mapping)
            templated = _templated(node)
            for key in node if templated else ():
                if key in templated:
                    refused = True
                    diagnostics.append(ContentDiagnostic(
                        "content.site-path-templated",
                        f"{layer.origin} names the parameter '{key}' with a template, under "
                        f"{'.'.join(mapping)}, where the content declares settings that validation checks before "
                        "deployment. Write the name without a template, so validation can see which setting the "
                        "Site sets.",
                        "site", source_path=layer.path,
                    ))
        for item in interface.renamed:
            if (
                read_site_value(containers, segments[item.path]) is not SITE_VALUE_ABSENT
                and read_site_value(containers, segments[item.replacement]) is not SITE_VALUE_ABSENT
            ):
                refused = True
                diagnostics.append(ContentDiagnostic(
                    "content.site-path-conflict",
                    f"{layer.origin} sets {item.path} and {item.replacement}. Keep {item.replacement} and "
                    f"remove {item.path} in that file.",
                    "site", source_path=layer.path,
                ))
        for path, (_, neutral) in listed.items():
            value = read_site_value(containers, segments[path])
            if value is SITE_VALUE_ABSENT or type(value) is type(neutral):
                continue
            refused = True
            name, phrase, remedy = _KINDS[type(neutral)]
            detail = (
                f"{layer.origin} sets {path} to null. Remove it to inherit the value, or set {phrase}."
                if value is None else
                f"{layer.origin} sets {path} to {_kind(value)}. It takes {name}. {remedy}"
            )
            diagnostics.append(ContentDiagnostic("content.invalid-type", detail, "site", source_path=layer.path))
        blocked: set[tuple[str, ...]] = set()
        for path in listed:
            for depth in range(1, len(segments[path])):
                above = segments[path][:depth]
                value = read_site_value(containers, above)
                if value is SITE_VALUE_ABSENT or value is None or isinstance(value, dict) or above in blocked:
                    continue
                refused = True
                blocked.add(above)
                diagnostics.append(ContentDiagnostic(
                    "content.invalid-type",
                    f"{layer.origin} sets {'.'.join(above)} to {_kind(value)}. It contains {path}, so it "
                    "takes a mapping.",
                    "site", source_path=layer.path,
                ))
    if refused:
        return Admission(site, tuple(diagnostics))

    merged = site_containers(site)
    resolved = _resolved_parameter_renames(site, interface, files)
    admitted = {
        "labels": site.labels, "parameters": _placed(site.parameters, resolved, aliases=False),
        "properties": site.properties,
    }
    writers = {path: _merged(files, path_segments)[1] for path, path_segments in segments.items()}
    renamed_from = {site_path_segments(item.path)[1]: item for item in interface.renamed}
    warnings = []
    for old_name, *_ in resolved:
        item = renamed_from[old_name]
        old = segments[item.path]
        old_layers = [
            layer for layer, containers in zip(layers, files)
            if read_site_value(containers, old) is not SITE_VALUE_ABSENT
        ]
        warnings.append(_renamed_warning(
            old_layers, item, read_site_value(merged, old), listed.get(item.replacement), site.required_features,
        ))

    replaced = {item.replacement: item.path for item in interface.renamed}
    needed: list[str] = []
    for path, (feature, neutral) in listed.items():
        if feature in site.required_features:
            continue
        new_value = read_site_value(admitted, segments[path])
        new_value = neutral if new_value is SITE_VALUE_ABSENT else new_value
        old_path = replaced.get(path)
        old_value = read_site_value(merged, segments[old_path]) if old_path else SITE_VALUE_ABSENT
        if _same(new_value, neutral if old_value is SITE_VALUE_ABSENT else old_value):
            continue
        if feature not in needed:
            needed.append(feature)
        remedy = (
            f"Add {feature} to the Site's requiredFeatures, so content that cannot honor the setting "
            "refuses the Site."
        )
        if old_value is SITE_VALUE_ABSENT:
            detail = f"Site '{site.name}' sets {path}, which needs {feature}. {remedy}"
        else:
            detail = (
                f"Site '{site.name}' sets {path}, which overrides {old_path} from "
                f"{layers[writers[old_path]].origin} and needs {feature}. {remedy}"
            )
        diagnostics.append(ContentDiagnostic("content.site-feature-undeclared", detail, "site"))

    return Admission(site, tuple(diagnostics), tuple(warnings), tuple(needed))


def _resolved_parameter_renames(
    site: Site, interface: ContentInterface, files: list[dict[str, Any]] | None = None,
) -> list[tuple[str, str, Any, bool]]:
    """Return each renamed parameter that a Site sets under its old name, with the value the merge keeps.

    Each entry is the old name, the new name, the value, and whether the old
    name gave it. When the Site sets both names, the last of its files that
    sets either name gives the value, as the Site merge keeps it. `files` are
    the containers of the layers that admission read, or None to read them.
    """
    parameters = site.parameters
    active = [
        (site_path_segments(item.path)[1], site_path_segments(item.replacement)[1]) for item in interface.renamed
    ]
    active = [(old, new) for old, new in active if old in parameters]
    if files is None and any(new in parameters for _, new in active):
        segments = _segments(interface)
        files = _layers(site, list(segments.values()), _named(segments))[1]
    resolved = []
    for old, new in active:
        from_old = new not in parameters
        if not from_old:
            old_writer = _merged(files, ("parameters", old))[1]
            new_writer = _merged(files, ("parameters", new))[1]
            from_old = old_writer is not None and (new_writer is None or old_writer > new_writer)
        resolved.append((old, new, parameters[old] if from_old else parameters[new], from_old))
    return resolved


def _placed(parameters: dict[str, Any], resolved: list[tuple[str, str, Any, bool]], aliases: bool) -> dict[str, Any]:
    """Return parameters with each renamed parameter at the first place that either of its names holds.

    The new name takes the value that the merge keeps. With `aliases`, the old
    name follows it with the same value, as `{{ site.parameters.* }}` reads
    it, and otherwise the old name is left out. Only top-level parameters are
    renamed, and no template reads their order, so the place only keeps the
    parameters in the order the Site wrote them, as a saved Site shows.
    """
    view = dict(parameters)
    for old, new, value, _ in resolved:
        place = min(index for index, key in enumerate(view) if key in (old, new))
        items = [(key, item) for key, item in view.items() if key not in (old, new)]
        items[place:place] = [(name, copy.deepcopy(value)) for name in ((new, old) if aliases else (new,))]
        view = dict(items)
    return view


def carried_parameters(site: Site, interface: ContentInterface) -> tuple[dict[str, Any], dict[str, str]]:
    """Return a Site's parameters with each renamed parameter under its new name only.

    Also returns the old name of each new name whose value the Site's old
    name gave, so a message can name the parameter as the Site wrote it.
    """
    resolved = _resolved_parameter_renames(site, interface)
    return _placed(site.parameters, resolved, aliases=False), {new: old for old, new, _, from_old in resolved if from_old}


def carried_site(site: Site, interface: ContentInterface) -> Site:
    """Return a Site with each renamed parameter under its new name only, as templates receive it."""
    resolved = _resolved_parameter_renames(site, interface)
    if not resolved:
        return site
    return replace(site, parameters=_placed(site.parameters, resolved, aliases=False))


def reference_parameters(site: Site, interface: ContentInterface) -> dict[str, Any]:
    """Return a Site's parameters as `{{ site.parameters.* }}` reads them.

    A renamed parameter reads under its new name, and under its old name too
    when the Site sets the old name. A Site that sets only the new name has
    no old name for a reference to read, as for any parameter it leaves out.
    """
    resolved = _resolved_parameter_renames(site, interface)
    return _placed(site.parameters, resolved, aliases=True) if resolved else site.parameters


def changed_settings(site: Site, interface: ContentInterface) -> tuple[tuple[str, Any], ...]:
    """Return each listed setting that an admitted Site sets to a value other than its neutral one.

    The pairs are a path and its value, in the order the interface lists them.
    """
    containers = site_containers(carried_site(site, interface))
    changed = []
    for path, (_feature, neutral) in interface.listed_paths.items():
        value = read_site_value(containers, site_path_segments(path))
        if value is not SITE_VALUE_ABSENT and not _same(value, neutral):
            changed.append((path, copy.deepcopy(value)))
    return tuple(changed)


def _segments(interface: ContentInterface) -> dict[str, tuple[str, ...]]:
    """Return the segments of every path that the interface lists or renamed."""
    return {
        path: site_path_segments(path)
        for path in (*interface.listed_paths, *(item.path for item in interface.renamed))
    }


def _named(segments: dict[str, tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Return each parameter mapping on the way to a listed or renamed setting.

    A templated name in one could resolve to the setting or to a key above it.
    """
    return sorted({
        path_segments[:depth]
        for path_segments in segments.values() if path_segments[0] == "parameters"
        for depth in range(1, len(path_segments))
    })


def _kind(value: Any) -> str:
    return {
        str: "a string", bool: "a boolean", int: "a number", float: "a number", list: "a list", dict: "a mapping",
    }.get(type(value), f"a {type(value).__name__}")


def site_near_misses(
    site: Site, interface: ContentInterface, accepted: frozenset[str] | None,
) -> tuple[str, ...]:
    """Return one local warning for each Site key that looks like a misspelled declared setting.

    A key warns when it sits in the same mapping as a listed or renamed
    setting and misspells its name, as `siteops.name_matching` defines: a
    different case, a trailing `s`, or typing errors that keep every word. A
    key that leaves out or rewords a word does not warn, since it can mean
    another setting. Two to four equally close settings are all named. The
    declared names themselves are quiet, and so is a top level parameter that
    a template in the plan accepts. `accepted` is None when no template in
    the plan runs for the Site, so no top level parameter is checked. A key
    close to a renamed setting suggests the new name.
    """
    candidates: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for path in interface.listed_paths:
        segments = site_path_segments(path)
        candidates.setdefault(segments[:-1], []).append((segments[-1], path))
    for item in interface.renamed:
        segments = site_path_segments(item.path)
        candidates.setdefault(segments[:-1], []).append((segments[-1], item.replacement))
    containers = site_containers(site)
    messages = []
    for container, names in candidates.items():
        mapping = read_site_value(containers, container)
        if not isinstance(mapping, dict) or (container == ("parameters",) and accepted is None):
            continue
        declared = {name for name, _ in names}
        for key in mapping:
            if not isinstance(key, str) or key in declared or (container == ("parameters",) and key in accepted):
                continue
            closest = set(name_matching.matches(key, [name for name, _ in names]))
            # An old name and its replacement suggest the same path, which is named once.
            suggestions = name_matching.choices(list(dict.fromkeys(
                suggestion for name, suggestion in names if name in closest
            )))
            if not suggestions:
                continue
            reason = (
                "which no template accepts" if container == ("parameters",)
                else "which the selected content does not declare"
            )
            named = suggestions[0] if len(suggestions) == 1 else f"one of: {', '.join(suggestions)}"
            messages.append(
                f"Site '{site.name}' sets {'.'.join((*container, key))}, {reason}. Did you mean {named}?"
            )
    return tuple(messages)


def renamed_parameters(interface: ContentInterface) -> dict[str, str]:
    """Return the new name of each renamed parameter by its old name.

    The content interface lets a parameter rename name only top-level
    parameters, so each name is one key of the merged parameters.
    """
    return {
        site_path_segments(item.path)[1]: site_path_segments(item.replacement)[1]
        for item in interface.renamed if item.path.startswith("parameters.")
    }


def parameter_rename_warning(reference: str, old_name: str, new_name: str, site: str | None = None) -> str:
    """The local warning for a parameter file that sets a renamed parameter under its old name."""
    resolved = "" if site is None else f" once its templates resolve for Site '{site}'"
    return (
        f"Parameter file {reference} sets {old_name}{resolved}, renamed {new_name}. The old name still works, and "
        "content from before the rename reads only it. Once every pipeline that reads that file uses content "
        "with the new name, use the new name in that file."
    )


def renamed_parameter_conflicts(
    names: Iterable[Any], interface: ContentInterface, reference: str, source: Path | None = None,
    site: str | None = None,
) -> tuple[ContentDiagnostic, ...]:
    """Refuse one parameter file whose names give a renamed parameter under both its old and its new name.

    `names` are the file's top-level names, as written, or with `site` as
    they resolve for that Site. A name that is not a string is left to the
    merge, which refuses it with `content.invalid-type`.
    """
    present = {name for name in names if isinstance(name, str)}
    resolved = "" if site is None else f" once its templates resolve for Site '{site}'"
    return tuple(
        ContentDiagnostic(
            "content.site-path-conflict",
            f"Parameter file {reference} sets {old} and its new name {new}{resolved}. Keep {new} and remove {old} "
            "in that file.",
            "parameters", source_path=source,
        )
        for old, new in renamed_parameters(interface).items() if old in present and new in present
    )


def carry_parameter_names(parameters: dict[Any, Any], interface: ContentInterface) -> dict[Any, Any]:
    """Return parameters with each renamed parameter under its new name, in the order they were written.

    Parameter files carry a rename before the tiers merge, as admission
    carries one in a Site's files, so the merge reads one setting under one
    name and keeps its documented precedence. A top-level name survives every
    merge, so carrying it in each file gives what merging under one name
    gives. The merged parameters carry once more after they resolve, for a
    name that only a key with a template gives. The caller first refuses
    parameters that set both names.
    """
    renamed = renamed_parameters(interface)
    if not any(isinstance(key, str) and key in renamed for key in parameters):
        return parameters
    return {renamed.get(key, key) if isinstance(key, str) else key: value for key, value in parameters.items()}
