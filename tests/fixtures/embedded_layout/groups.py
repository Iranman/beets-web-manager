# How real Beets groups folders into albums: ``beets.importer.tasks.albums_in_dir``
# (the walk ``beet import`` itself uses), with Beets' default config (BEETSDIR
# is an empty temp folder). argv[1] is a JSON list of folders; prints one JSON
# line {folder: [[audio file paths relative to it] per album Beets would make]}.
import json, os, sys, tempfile
os.environ["BEETSDIR"] = tempfile.mkdtemp()
from beets.importer.tasks import albums_in_dir

AUDIO = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aiff", ".ape", ".wv", ".alac", ".aac"}
out = {}
for raw in json.loads(sys.argv[1]):
    folder = os.path.normpath(raw)
    albums = []
    for _paths, items in albums_in_dir(folder):
        audio = sorted(os.path.relpath(i, folder).replace(os.sep, "/") for i in items
                       if os.path.splitext(i)[1].lower() in AUDIO)
        if audio:
            albums.append(audio)
    out[raw] = albums
print(json.dumps(out))
