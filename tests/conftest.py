import pytest


class IdleWorker:
    """Stands in for the ingestion worker, which would connect to a database at startup."""

    def __init__(self, settings, metrics) -> None:
        pass

    def wake(self) -> None:
        pass

    def stop(self) -> None:
        pass


@pytest.fixture(autouse=True)
def idle_ingest_worker(monkeypatch):
    monkeypatch.setattr("app.main.IngestWorker", IdleWorker)
