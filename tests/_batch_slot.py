"""Download All reserves its one batch slot in the route and the job body
gives it back (#889 review round 5). A test that mocks ``jobs.start_python``
never runs that body, so it frees the slot itself."""


def free_download_all_slot() -> None:
    import routes_acquisition
    with routes_acquisition._acq_batch_guard:
        lock = routes_acquisition._acq_download_all_lock
        if lock.locked():
            routes_acquisition._acq_batch_holder.update(job_id="", body_started=False)
            lock.release()
