from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from dubber.storage import write_json_atomic


def test_atomic_json_writers_never_expose_partial_file(tmp_path):
    path = tmp_path / "shared.json"

    def writer(worker: int) -> None:
        for iteration in range(20):
            write_json_atomic(
                path,
                {"worker": worker, "iteration": iteration, "payload": "x" * 500},
            )

    with ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(writer, range(6)))

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["worker"] in range(6)
    assert data["iteration"] in range(20)
    assert not list(tmp_path.glob("*.tmp"))
