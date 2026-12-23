"""Fields-limited bulk library reads (plugin 1.18.0, capability ``library_fields``).

Stock web's ``GET /item/`` and ``GET /album/`` serialise every field of every
row, and ``/item/`` also stats every item's file for its size. Web Manager's
library builder needs about a dozen fields, so this route returns only those,
read through Beets' own Library API. Field names come from a fixed allowlist;
request input never reaches a query or an attribute lookup outside it.
"""

import re

from flask import current_app, g, jsonify, request
from beets import config as beets_config
from beets import util
from beets.dbcore.query import AndQuery, MatchQuery
from beets.library import Item, parse_query_string
from beets.library.models import DefaultTemplateFunctions
from beets.util.functemplate import get_template
from beets.util.pathformats import PF_KEY_DEFAULT

from . import operations as ops

READ_FIELDS = {
    "item": frozenset({
        "id", "path", "album_id", "title", "track", "disc", "tracktotal", "mb_trackid",
        "albumartist", "artist", "album", "year",
    }),
    "album": frozenset({
        "id", "album", "albumartist", "artist", "albumartist_credit", "albumartists", "albumartists_credit",
        "mb_albumartistid", "mb_albumartistids", "mb_albumid", "mb_releasegroupid",
        "albumtype", "albumtypes", "artpath",
    }),
}
_PATH_FIELD = {"item": "path", "album": "artpath"}
_ROOT = {"item": "items", "album": "albums"}

def _bad(message: str, code: str):
    return jsonify({"error": message, "error_code": code}), 400


@ops.webmanager_bp.route("/fields/<string:entity>", methods=["GET"])
def read_fields(entity: str):
    """``GET /webmanager/fields/<item|album>?fields=a,b`` -> ``{"items"|"albums": [...]}``.

    ``id`` is always returned. Paths follow stock web's ``include_paths``:
    absolute text when it is on, left out when it is off."""
    allowed = READ_FIELDS.get(entity)
    if allowed is None:
        return _bad("entity must be item or album", "INVALID_ENTITY")
    fields = {f for f in request.args.get("fields", "").split(",") if f}
    if not fields:
        return _bad("fields is required", "INVALID_FIELD")
    unknown = fields - allowed
    if unknown:
        # Echo nothing from the request: the names are user input.
        return _bad(f"{len(unknown)} field(s) are not readable here", "INVALID_FIELD")
    fields.add("id")
    path_field = _PATH_FIELD[entity]
    if not current_app.config.get("INCLUDE_PATHS", False):
        fields.discard(path_field)
    names = sorted(fields)

    lib = g.lib
    rows = []
    for obj in (lib.items() if entity == "item" else lib.albums()):
        row = {name: obj.get(name) for name in names}
        if path_field in row:
            value = row[path_field]
            row[path_field] = util.displayable_path(value) if value else ""
        rows.append(row)
    return jsonify({_ROOT[entity]: rows})


# ---------------------------------------------------------------------------
# Destination preview (plugin 1.30.0, capability ``destination_preview``).
#
# Where Beets would put tracks that are not imported yet: unsaved Items built
# from the selected release's metadata, placed by Beets' own path-format
# selection, template evaluation, replacements and legalization
# (Item.destination). The answer is ``reliable`` only when every field the
# chosen format (and every query Beets checks before it) reads was supplied,
# every template function is a Beets built-in, and %aunique{} cannot add a
# disambiguator. Otherwise the caller must not show the path as fact.
# ---------------------------------------------------------------------------

_DEST_ALBUM_FIELDS = ("albumartist", "albumartist_credit", "mb_albumartistid", "album", "year",
                      "mb_releasegroupid", "mb_albumid")
# beetsplug.musicbrainz.VARIOUS_ARTISTS_ID
_VA_ARTIST_ID = "89ad4ac3-39f7-470e-963a-56509c546377"
_DEST_ITEM_FIELDS = ("title", "track")
_DEST_MAX_ITEMS = 1000
_DEST_MAX_TEXT = 1000
_EXT_RE = re.compile(r"[A-Za-z0-9]{1,10}")
# %ifdef{field} names its field as text, which the template parser does not
# report, so it is treated like a plugin function.
_BUILTIN_TEMPLATE_FUNCS = frozenset(
    n[len("tmpl_"):] for n in dir(DefaultTemplateFunctions) if n.startswith("tmpl_")
) - {"ifdef"}
# Item.destination needs an id, and an album import's items are not
# `singleton:true`; -1 is no row's id, so nothing in the library is matched
# or memoised against these unsaved Items. They are never stored.
_NO_ROW = -1


def _dest_value(field: str, value):
    if field in ("year", "track"):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 99999:
            raise ValueError(field)
        return value
    if not isinstance(value, str) or len(value) > _DEST_MAX_TEXT:
        raise ValueError(field)
    return value


def _template_names(fmt: str):
    _exprs, varnames, funcnames = get_template(fmt).expr.translate()
    return set(varnames), set(funcnames)


@ops.webmanager_bp.route("/destination_preview", methods=["POST"])
def destination_preview():
    """``POST /webmanager/destination_preview`` with
    ``{"album": {albumartist, album, year, mb_releasegroupid, mb_albumid},
    "items": [{title, track, ext}]}`` -> ``{"reliable", "reasons",
    "path_query", "path_format", "items": [{"destination"}]}``. Read-only:
    nothing is added to the library and no file is touched."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("album"), dict) or not isinstance(body.get("items"), list):
        return _bad("album (object) and items (list) are required", "INVALID_REQUEST")
    raw_album, raw_items = body["album"], body["items"]
    if not raw_items or len(raw_items) > _DEST_MAX_ITEMS:
        return _bad(f"items must hold 1-{_DEST_MAX_ITEMS} entries", "INVALID_REQUEST")
    try:
        album = {f: _dest_value(f, raw_album[f]) for f in _DEST_ALBUM_FIELDS if raw_album.get(f) not in (None, "")}
        rows = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ValueError("item")
            ext = raw.get("ext", "")
            if not isinstance(ext, str) or not _EXT_RE.fullmatch(ext):
                raise ValueError("ext")
            rows.append(({f: _dest_value(f, raw[f]) for f in _DEST_ITEM_FIELDS if raw.get(f) not in (None, "")}, ext))
    except ValueError as ex:
        # Named from our own allowlist, never from the exception or request.
        field = next((f for f in _DEST_ALBUM_FIELDS + _DEST_ITEM_FIELDS + ("ext", "item") if f == str(ex)), "a field")
        return _bad(f"{field} has an invalid value", "INVALID_FIELD")

    lib = g.lib
    # What Beets' MusicBrainz source and autotag write: a Various Artists
    # release (by artist id) is comp with albumartist `va_name`; otherwise
    # albumartist is the canonical name, or the credit text when the
    # `artist_credit` option is on.
    known = set(album) | {"album_id"}
    comp = False
    if "mb_albumartistid" in album:
        known.add("comp")
        comp = album["mb_albumartistid"] == _VA_ARTIST_ID
    if comp:
        album["albumartist"] = album["albumartist_credit"] = beets_config["va_name"].as_str()
        known |= {"albumartist", "albumartist_credit"}
    elif beets_config["artist_credit"].get(bool) and album.get("albumartist_credit"):
        album["albumartist"] = album["albumartist_credit"]
    # Values the import rewrites from options Web Manager does not model.
    unknown_after_import = set()
    if beets_config["original_date"].get(bool):
        unknown_after_import.add("year")  # the import writes original_year to year
    if beets_config["per_disc_numbering"].get(bool):
        unknown_after_import.add("track")  # numbered per disc, not per release
    if beets_config["import"]["languages"].as_str_seq():
        # Beets may use a localized alias for names and titles.
        unknown_after_import |= {"albumartist", "albumartist_credit", "album", "title"}

    reasons = set()
    out = []
    selected = (None, None)
    for fields, ext in rows:
        item = Item(lib, **album, **fields, comp=comp, id=_NO_ROW, album_id=_NO_ROW)
        item_known = (known | set(fields)) - unknown_after_import
        # Beets' own selection order (Item.destination): first matching query, else default.
        checked = set()
        query_str, fmt = None, None
        for q_str, q_fmt in lib.path_formats:
            if q_str == PF_KEY_DEFAULT:
                continue
            query, _ = parse_query_string(q_str, Item)
            checked |= set(query.field_names)
            if query.match(item):
                query_str, fmt = q_str, q_fmt
                break
        else:
            query_str, fmt = next(((q, f) for q, f in lib.path_formats if q == PF_KEY_DEFAULT), (None, None))
        if fmt is None:
            return jsonify({"error": "Beets has no default path format", "error_code": "NO_DEFAULT_PATH_FORMAT"}), 409
        selected = (query_str, fmt)
        varnames, funcnames = _template_names(fmt)
        for name in sorted((checked | varnames) - item_known):
            reasons.add(f"Beets' path format uses ${name}, which is only known after import")
        for name in sorted(funcnames - _BUILTIN_TEMPLATE_FUNCS):
            reasons.add(f"Beets' path format uses %{name}{{}} from a plugin or option Web Manager cannot evaluate ahead of import")
        if "aunique" in funcnames:
            if re.search(r"%aunique\{[^}]", fmt):
                reasons.add("Beets' path format passes its own keys to %aunique{}")
            else:
                keys = beets_config["aunique"]["keys"].as_str().split()
                if set(keys) - item_known:
                    reasons.add("%aunique{} compares fields that are only known after import")
                else:
                    try:
                        twin = lib.albums(AndQuery([MatchQuery(k, item.get(k)) for k in keys])).get()
                    except Exception:
                        twin = True  # cannot tell, so do not claim the folder
                    if twin is not None:
                        reasons.add("The library already has an album with the same "
                                    + ", ".join(keys) + "; Beets may add a disambiguator to the folder name")
        out.append({"destination": util.displayable_path(item.destination(extension=ext))})
    return jsonify({
        "reliable": not reasons,
        "reasons": sorted(reasons),
        "path_query": selected[0],
        "path_format": selected[1],
        "library_directory": util.displayable_path(lib.directory),
        "items": out,
    })
