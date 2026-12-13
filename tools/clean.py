from pathlib import Path

legacy_db = Path(__file__).resolve().parents[1] / 'data' / 'nimbus.sqlite3'
for legacy_file in (legacy_db, Path(str(legacy_db) + '-wal'), Path(str(legacy_db) + '-shm')):
    if legacy_file.exists():
        legacy_file.unlink()
print('Removed the retained SQLite backup. `make clean` also removes PostgreSQL, Qdrant, and Ollama volumes; fixtures are preserved.')
