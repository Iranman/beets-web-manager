"""Fields-limited bulk library reads (plugin 1.18.0, capability ``library_fields``).

Stock web's ``GET /item/`` and ``GET /album/`` serialise every field of every
row, and ``/item/`` also stats every item's file for its size. Web Manager's
library builder needs about a dozen fields, so this route returns only those,
read through Beets' own Library API. Field names come from a fixed allowlist;
request input never reaches a query or an attribute lookup outside it.
"""

import re
from itertools import islice

from flask import current_app, g, jsonify, request
from beets import config as beets_config
from beets import util
from beets.dbcore.query import AndQuery, MatchQuery
from beets.library import Album, Item, parse_query_string
from beets.library.models import DefaultTemplateFunctions
from beets.util.functemplate import get_template
from beets.util.pathformats import PF_KEY_DEFAULT

from . import operations as ops

READ_FIELDS = {
    "item": frozenset({
        "id", "path", "album_id", "title", "track", "disc", "tracktotal", "disctotal", "mb_trackid",
        "albumartist", "artist", "album", "year",
        # 1.30.0: MusicBrainz coverage and the playlist match index.
        "mb_albumid", "mb_releasegroupid", "mb_albumartistid", "mb_albumartistids",
        "format", "bitrate", "length",
    }),
    "album": frozenset({
        "id", "album", "albumartist", "artist", "albumartist_credit", "albumartists", "albumartists_credit",
        "mb_albumartistid", "mb_albumartistids", "mb_albumid", "mb_releasegroupid",
        "albumtype", "albumtypes", "artpath",
        "year",  # 1.30.0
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

    # 1.32.0: ?offset=&limit= reads one page in Beets' own order, plus the
    # total. Without limit every row is returned, as before.
    page = None
    if "limit" in request.args or "offset" in request.args:
        try:
            page = (int(request.args.get("offset", 0)), int(request.args.get("limit", 50)))
        except ValueError:
            page = (-1, 0)
        if page[0] < 0 or page[1] < 1:
            return _bad("offset must be >= 0 and limit >= 1", "INVALID_REQUEST")

    lib = g.lib
    results = lib.items() if entity == "item" else lib.albums()
    total = len(results)  # Beets counts the fetched rows without building objects
    # Clamped to the row count: islice refuses values above sys.maxsize.
    objs = islice(results, min(page[0], total), min(page[0] + page[1], total)) if page else results
    model = Item if entity == "item" else Album
    # Beets rebuilds the merged plugin field-getter map on every field read
    # (Model._get -> _getters() -> plugins.item_field_getters()), about a third
    # of a whole-library read. Take it once per request and hand it to each
    # row object, which this request built and then drops; Beets itself and
    # every other read are untouched, and a getter a plugin adds later is
    # picked up by the next request.
    getters = model._getters()
    rows = []
    for obj in objs:
        obj._getters = lambda: getters
        row = {name: obj.get(name) for name in names}
        if path_field in row:
            value = row[path_field]
            row[path_field] = util.displayable_path(value) if value else ""
        rows.append(row)
    if page:
        return jsonify({_ROOT[entity]: rows, "total": total, "offset": page[0], "limit": page[1]})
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
                      "mb_releasegroupid", "mb_albumid", "disctotal", "tracktotal")
# beetsplug.musicbrainz.VARIOUS_ARTISTS_ID
_VA_ARTIST_ID = "89ad4ac3-39f7-470e-963a-56509c546377"
# track: the release-wide index; medium_index/medium_total: the position on
# the disc and the disc's track count (Beets' TrackInfo names).
_DEST_ITEM_FIELDS = ("title", "track", "disc", "medium_index", "medium_total")
_DEST_INT_FIELDS = frozenset({"year", "track", "disc", "medium_index", "medium_total", "disctotal", "tracktotal"})
_ALL = None
# Loaded Beets plugins that can change, during import and before the files
# are moved, a field the preview supplies. _ALL: any field. A plugin listed
# in neither table is treated as _ALL: unknown means not computable. Plugins
# that only add template functions or fields (the, bucket, inline,
# discpath, ...) are caught by the unknown-name check instead.
_IMPORT_FIELD_REWRITES = {
    "ftintitle": {"title"},           # moves "feat. X" from the track artist into the title
    "fromfilename": {"title", "track"},
    "rewrite": _ALL, "advancedrewrite": _ALL, "substitute": _ALL, "titlecase": _ALL,
}
_NO_IMPORT_FIELD_REWRITES = frozenset({
    "webmanager", "web", "musicbrainz", "discogs", "spotify", "deezer", "beatport", "chroma",
    "fetchart", "embedart", "lyrics", "lastgenre", "replaygain", "scrub", "mbsync", "mbsubmit",
    "listenbrainz", "lastimport", "info", "duplicates", "missing", "badfiles", "permissions",
    "plexupdate", "embyupdate", "kodiupdate", "sonosupdate", "subsonicupdate", "mpdupdate",
    "smartplaylist", "playlist", "importfeeds", "export", "random", "edit", "unimported",
    "thumbnails", "hook", "the", "bucket", "discpath", "albumtypes", "types", "importadded",
    "keyfinder", "autobpm", "acousticbrainz", "parentwork", "ihate", "filefilter",
})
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


def _plugin_field_rewrites():
    """{plugin name: fields it may rewrite at import, or _ALL} for the loaded plugins."""
    out = {}
    for name in ops.get_loaded_plugin_names():
        if name in _NO_IMPORT_FIELD_REWRITES:
            continue
        # The options read below have the plugins' own defaults once they
        # load; anything unreadable counts as "may rewrite everything".
        try:
            if name == "inline":  # a field it defines can shadow a real one
                keys = [beets_config[k].keys() if beets_config[k].exists() else [] for k in ("item_fields", "album_fields")]
                out[name] = set(keys[0]) | set(keys[1])
            elif name == "zero":  # changes library fields only with update_database
                if beets_config["zero"]["update_database"].exists() and beets_config["zero"]["update_database"].get(bool):
                    out[name] = set(beets_config["zero"]["fields"].as_str_seq())
            elif name == "convert":  # auto-convert changes the extension
                if not beets_config["convert"]["auto"].exists() or beets_config["convert"]["auto"].get(bool):
                    out[name] = _ALL
            else:
                out[name] = _IMPORT_FIELD_REWRITES.get(name, _ALL)
        except Exception:
            out[name] = _ALL
    return out


def _dest_value(field: str, value):
    if field in _DEST_INT_FIELDS:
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
    media_formats = body.get("media_formats", [])
    if (not isinstance(media_formats, list) or len(media_formats) > 100
            or not all(isinstance(f, str) and len(f) <= 100 for f in media_formats)):
        return _bad("media_formats must be a list of short strings", "INVALID_REQUEST")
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
    if beets_config["match"]["preferred"]["countries"].as_str_seq():
        unknown_after_import.add("year")  # the import may pick another country's release date
    if beets_config["import"]["set_fields"].exists():
        # Applied to the album and its items after add, before the move.
        unknown_after_import |= set(beets_config["import"]["set_fields"].keys())
    if beets_config["import"]["languages"].as_str_seq():
        # Beets may use a localized alias for names and titles.
        unknown_after_import |= {"albumartist", "albumartist_credit", "album", "title"}
    # Beets numbers tracks only on media it does not ignore.
    numbering_known = not (set(media_formats) & set(beets_config["match"]["ignored_media"].as_str_seq()))
    per_disc = beets_config["per_disc_numbering"].get(bool)
    rewrites = _plugin_field_rewrites()

    reasons = set()
    from . import canonical_path
    if "mb_albumartistid" in album and canonical_path.uses_field(lib):
        held = canonical_path.hold_reason(album, singleton=False, lib=lib)  # resolves a cache miss
        if held:
            reasons.add(f"The artist folder ($canonical_artist) does not resolve ({held['reason']}); "
                        "Beets would hold this import for Review")
        else:
            known.add(canonical_path.FIELD)
    placed = []
    selected = (None, None)
    # Parsed once per request; Beets checks them in this order.
    queries = [(q_str, parse_query_string(q_str, Item)[0], q_fmt)
               for q_str, q_fmt in lib.path_formats if q_str != PF_KEY_DEFAULT]
    default = next(((q, f) for q, f in lib.path_formats if q == PF_KEY_DEFAULT), (None, None))
    twins = {}  # %aunique key values -> whether the library has such an album
    for fields, ext in rows:
        # TrackInfo.item_data: track is the release-wide index, or the
        # position on the disc (and tracktotal the disc's count) with
        # per_disc_numbering.
        medium_index, medium_total = fields.pop("medium_index", None), fields.pop("medium_total", None)
        item_album = dict(album)
        if per_disc:
            fields.pop("track", None)
            if medium_index is not None:
                fields["track"] = medium_index
            item_album.pop("tracktotal", None)
            if medium_total is not None:
                item_album["tracktotal"] = medium_total
        if not numbering_known:
            fields.pop("track", None)
            item_album.pop("tracktotal", None)
        item = Item(lib, **item_album, **fields, comp=comp, id=_NO_ROW, album_id=_NO_ROW)
        item_known = (known - {"tracktotal"} | set(item_album) | set(fields)) - unknown_after_import
        # Beets' own selection order (Item.destination): first matching query, else default.
        checked = set()
        query_str, fmt = None, None
        for q_str, query, q_fmt in queries:
            checked |= set(query.field_names)
            if query.match(item):
                query_str, fmt = q_str, q_fmt
                break
        else:
            query_str, fmt = default
        if fmt is None:
            return jsonify({"error": "Beets has no default path format", "error_code": "NO_DEFAULT_PATH_FORMAT"}), 409
        selected = (query_str, fmt)
        varnames, funcnames = _template_names(fmt)
        for name in sorted((checked | varnames) - item_known):
            reasons.add(f"Beets' path format uses ${name}, which is only known after import")
        for plugin, changed in sorted(rewrites.items()):
            hit = (checked | varnames) & item_known if changed is _ALL else (checked | varnames) & changed
            if hit:
                reasons.add(f"The Beets plugin {plugin} can change "
                            + ", ".join(f"${n}" for n in sorted(hit)) + " during import")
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
                    values = tuple((k, item.get(k)) for k in keys)
                    if values not in twins:
                        try:
                            twins[values] = lib.albums(AndQuery([MatchQuery(k, v) for k, v in values])).get() is not None
                        except Exception:
                            twins[values] = True  # cannot tell, so do not claim the folder
                    if twins[values]:
                        reasons.add("The library already has an album with the same "
                                    + ", ".join(keys) + "; Beets may add a disambiguator to the folder name")
        placed.append((item, ext))
    # Beets evaluates the template (plugin functions, inline fields) only
    # for a preview that will be shown; an unreliable one keeps the item
    # count with empty destinations, which callers do not read.
    out = [{"destination": "" if reasons else util.displayable_path(item.destination(extension=ext))}
           for item, ext in placed]
    return jsonify({
        "reliable": not reasons,
        "reasons": sorted(reasons),
        "path_query": selected[0],
        "path_format": selected[1],
        "library_directory": util.displayable_path(lib.directory),
        "items": out,
    })


@ops.webmanager_bp.route("/path-settings", methods=["GET"])
def path_settings():
    """``GET /webmanager/path-settings`` (plugin 1.34.0, capability
    ``path_settings``): the settings Beets uses to turn a name into a path
    component, so Web Manager builds artist-folder names exactly as Beets
    does (ADR 0008): ``replace`` (the user's ``replace:`` patterns, in
    order, as ``[pattern, replacement]``), ``asciify_paths``,
    ``max_filename_length`` (Beets' effective value), ``path_sep_replace``
    and ``drive_sep_replace``. Read-only."""
    lib = g.lib
    return jsonify({
        "replace": [[regex.pattern, repl] for regex, repl in (getattr(lib, "replacements", None) or [])],
        "asciify_paths": bool(beets_config["asciify_paths"].get(bool)),
        "max_filename_length": int(util.get_max_filename_length()),
        "path_sep_replace": beets_config["path_sep_replace"].as_str(),
        "drive_sep_replace": beets_config["drive_sep_replace"].as_str(),
    })
