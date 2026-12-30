"""Keep a test's Lidarr wanted-list walk (and the artist index) its own:
the walk checkpoint is a file under WEB_MANAGER_DATA_DIR, so an unfinished
walk would otherwise be resumed by the next test."""
import tempfile
from pathlib import Path
from unittest import mock


def isolate_lidarr_walk(case) -> Path:
    import backend.acquisition_service as acq
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / "lidarr_wanted_walk.json"
    for patcher in (mock.patch.object(acq, "_LIDARR_WALK_FILE", path),
                    mock.patch.dict(acq._lidarr_artist_index_cache, {"at": 0.0, "url": "", "artists": None})):
        patcher.start()
        case.addCleanup(patcher.stop)
    return path
