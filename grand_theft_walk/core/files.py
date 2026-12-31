"""SQLite app state, incremental exploration, and static file utilities."""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path, PureWindowsPath


from grand_theft_walk.paths import ROOT, PACKAGE


STATE_ROOT = ROOT
DATABASE = STATE_ROOT / 'runtime' / 'state.sqlite3'
_READY_DATABASES = set()


class StateStore:
    """One transactional database shared by controllers, chat and streaming."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else DATABASE

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        initialize = self.path not in _READY_DATABASES or not self.path.is_file()
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            if initialize:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE IF NOT EXISTS records ('
                           'key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL)')
                _READY_DATABASES.add(self.path)
            with db:
                yield db

    def read(self, key):
        with self.connect() as db:
            row = db.execute('SELECT value FROM records WHERE key=?', (key,)).fetchone()
        if row is None:
            raise FileNotFoundError(key)
        return json.loads(row[0])

    def write(self, key, value):
        with self.connect() as db:
            db.execute('INSERT INTO records VALUES (?,?,?) ON CONFLICT(key) DO UPDATE '
                       'SET value=excluded.value, updated=excluded.updated',
                       (key, json.dumps(value, separators=(',', ':'), allow_nan=False), time.time()))

    def delete(self, key):
        with self.connect() as db:
            db.execute('DELETE FROM records WHERE key=?', (key,))


def state_key(path):
    path = Path(os.path.abspath(path))
    if path.is_relative_to(PACKAGE / "games"):
        relative = path.relative_to(PACKAGE)
        if len(relative.parts) >= 3 and relative.parts[2] == "runtime":
            # Existing records are keyed by the original game runtime path.
            path = ROOT / relative
    return os.path.normcase(path).replace(chr(92), '/')


def read_state(path):
    return StateStore().read(state_key(path))


def write_state(path, value):
    StateStore().write(state_key(path), value)


def state_exists(path):
    with StateStore().connect() as db:
        return db.execute('SELECT 1 FROM records WHERE key=?', (state_key(path),)).fetchone() is not None


def delete_state(path):
    StateStore().delete(state_key(path))


def state_paths(directory):
    prefix = state_key(directory) + '/'
    with StateStore().connect() as db:
        return [Path(key) for key, in db.execute('SELECT key FROM records WHERE substr(key,1,?)=? ORDER BY key',
                (len(prefix), prefix)) if '/' not in key[len(prefix):]]


def _retry_file_access(operation, *args, **kwargs):
    # Windows can briefly deny access while another process replaces the file.
    for attempt in range(6):
        try:
            return operation(*args, **kwargs)
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.005 * 2**attempt)


def read_json(path):
    return json.loads(_retry_file_access(path.read_text, encoding="utf-8"))


def sha256(path):
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Expected a file: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def component_mismatches(definition, directory):
    """Use the same installed-file checks for setup and launch readiness."""
    mismatches = []
    expected_files = [(entry["path"], entry["sha256"]) for entry in definition["files"]]
    expected_files += list(definition.get("required_hashes", {}).items())
    for name, expected in expected_files:
        actual = sha256(under(directory, name))
        if actual != expected:
            mismatches.append({"path": name, "expected": expected, "actual": actual})
    for name in definition.get("required_files", []):
        if not under(directory, name).is_file():
            mismatches.append({"path": name, "expected": "original game data", "actual": None})
    return mismatches


def under(root, name):
    """Reject traversal, drive paths, alternate streams and linked parents."""
    root = Path(root).absolute()
    windows = PureWindowsPath(name)
    if (not name or windows.is_absolute() or windows.drive or ":" in name
            or ".." in windows.parts or not windows.parts
            or any(part.endswith((" ", ".")) for part in windows.parts)):
        raise ValueError(f"Invalid package path: {name}")
    path = root.joinpath(*windows.parts)
    if not path.resolve().is_relative_to(root.resolve()) or path == root:
        raise ValueError(f"Path escapes installation: {name}")
    current = path
    while current != root.parent:
        if current.exists() or current.is_symlink():
            attributes = current.lstat()
            if stat.S_ISLNK(attributes.st_mode) or getattr(attributes, "st_file_attributes", 0) & 0x400:
                raise ValueError(f"Linked paths cannot be installed over: {current}")
        if current == root:
            break
        current = current.parent
    return path


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        _retry_file_access(temporary.write_bytes, data)
        _retry_file_access(temporary.replace, path)
    finally:
        _retry_file_access(temporary.unlink, missing_ok=True)


def atomic_json(path, value):
    atomic_bytes(path, (json.dumps(value, indent=2) + "\n").encode("utf-8"))


def put_file(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
    finally:
        _retry_file_access(temporary.unlink, missing_ok=True)


class ExplorationStore:
    """Incremental counters and bounded trails, isolated by game in the same DB."""

    def __init__(self, path, trail_limit=4096):
        self.scope = state_key(path)
        self.trail_limit = trail_limit
        with StateStore().connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS counters (scope TEXT, name TEXT, key TEXT, value INTEGER, '
                       'PRIMARY KEY(scope,name,key)) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS trail (id INTEGER PRIMARY KEY, scope TEXT, x REAL, y REAL, z REAL)')
            if 'connected' not in {row[1] for row in db.execute('PRAGMA table_info(trail)')}:
                db.execute('ALTER TABLE trail ADD COLUMN connected INTEGER NOT NULL DEFAULT 1')
            db.execute('CREATE INDEX IF NOT EXISTS trail_scope ON trail(scope,id)')

    def connect(self):
        return sqlite3.connect(DATABASE, timeout=.1)

    def load(self):
        with closing(self.connect()) as db:
            trail = db.execute('SELECT x,y,z,connected FROM (SELECT id,x,y,z,connected FROM trail WHERE scope=? '
                               'ORDER BY id DESC LIMIT ?) ORDER BY id', (self.scope, self.trail_limit)).fetchall()
            result = {'recent_ground': [list(row[:3]) for row in trail],
                      'trail_connections': [row[3] for row in trail]}
            for name, key, count in db.execute("SELECT name,key,value FROM counters WHERE scope=? "
                                             "AND name='coverage'", (self.scope,)):
                result.setdefault(name, []).append(json.loads(key) + [count])
            return result

    def save(self, counters, recent_ground):
        batches = {name: set(counter.pending) for name, counter in counters.items()}
        rows, removed = [], []
        for name, keys in batches.items():
            for key in keys:
                encoded = json.dumps(key, separators=(',', ':'))
                value = counters[name][key]
                if value > 0:
                    rows.append((self.scope, name, encoded, value))
                else:
                    removed.append((self.scope, name, encoded))
        with closing(self.connect()) as db, db:
            db.executemany('INSERT INTO counters VALUES (?,?,?,?) ON CONFLICT(scope,name,key) '
                           'DO UPDATE SET value=excluded.value', rows)
            db.executemany('DELETE FROM counters WHERE scope=? AND name=? AND key=?', removed)
            if recent_ground.cleared:
                db.execute('DELETE FROM trail WHERE scope=?', (self.scope,))
            db.executemany('INSERT INTO trail(scope,x,y,z,connected) VALUES (?,?,?,?,?)',
                           [(self.scope, *point, connected) for point, connected in
                            zip(recent_ground.pending, recent_ground.pending_connections)])
            db.execute('DELETE FROM trail WHERE scope=? AND id NOT IN '
                       '(SELECT id FROM trail WHERE scope=? ORDER BY id DESC LIMIT ?)',
                       (self.scope, self.scope, self.trail_limit))
        for name, keys in batches.items():
            counters[name].pending.difference_update(keys)
        recent_ground.pending.clear()
        recent_ground.pending_connections.clear()
        recent_ground.cleared = False


class NavigationHistory:
    """Durable travel and decisions; only the active working set is bounded."""

    def __init__(self, path, *, database=None):
        self.scope = state_key(path)
        self.database = Path(database) if database is not None else DATABASE
        self.session = self.segment = None
        self.samples, self.events = [], []
        self.flushed_at = 0.
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS navigation_samples ('
                       'id INTEGER PRIMARY KEY,scope TEXT,session TEXT,segment TEXT,recorded REAL,'
                       'active REAL,walked REAL,x REAL,y REAL,z REAL,dx REAL,dy REAL,'
                       'heading REAL,course REAL,forward_heading REAL,flags INTEGER)')
            db.execute('CREATE INDEX IF NOT EXISTS navigation_samples_route '
                       'ON navigation_samples(scope,session,segment,id)')
            db.execute('CREATE TABLE IF NOT EXISTS navigation_events ('
                       'id INTEGER PRIMARY KEY,scope TEXT,session TEXT,recorded REAL,kind TEXT,details TEXT)')
            db.execute('CREATE INDEX IF NOT EXISTS navigation_events_scope '
                       'ON navigation_events(scope,recorded)')
            db.execute('CREATE TABLE IF NOT EXISTS navigation_state ('
                       'scope TEXT PRIMARY KEY,session TEXT,segment TEXT,updated REAL,metadata TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS navigation_hazards ('
                       'scope TEXT,cell TEXT,x REAL,y REAL,z REAL,updated REAL,'
                       'PRIMARY KEY(scope,cell))')

    def hazards(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT x,y,z FROM navigation_hazards WHERE scope=? '
                              'ORDER BY updated DESC LIMIT 512', (self.scope,)).fetchall()

    def remember_hazard(self, position):
        cell = ','.join(str(round(value / size)) for value, size in zip(position, (4, 4, 3)))
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO navigation_hazards VALUES (?,?,?,?,?,?) '
                       'ON CONFLICT(scope,cell) DO UPDATE SET updated=excluded.updated',
                       (self.scope, cell, *position, time.time()))

    def connect(self):
        return sqlite3.connect(self.database, timeout=.1)

    def start(self, session, wall=None):
        wall = time.time() if wall is None else wall
        self.session, self.segment = session, uuid.uuid4().hex
        with closing(self.connect()) as db:
            row = db.execute('SELECT session,segment,updated,metadata FROM navigation_state WHERE scope=?',
                             (self.scope,)).fetchone()
            game_session = session.split(':', 1)[0]
            if not row or row[0].split(':', 1)[0] != game_session or not 0 <= wall - row[2] <= 60:
                return {}, []
            self.segment = row[1]
            metadata = json.loads(row[3])
            samples = db.execute('SELECT active,x,y,z,walked,dx,dy FROM ('
                                 'SELECT * FROM navigation_samples WHERE scope=? '
                                 'AND (session=? OR (session=? AND segment=?)) '
                                 'AND active>=? ORDER BY id DESC LIMIT 12000) ORDER BY id',
                                 (self.scope, game_session, row[0], row[1],
                                  metadata.get('journey_time', 0) - 3600)).fetchall()
        return metadata, [(t, (x, y, z), d, (dx, dy) if dx is not None else None)
                          for t, x, y, z, d, dx, dy in samples]

    def new_segment(self, reason):
        self.segment = uuid.uuid4().hex
        self.event('history_boundary', {'reason': reason})

    def sample(self, row, *, heading=None, course=None, forward_heading=None, flags=0):
        active, point, walked, direction = row
        self.samples.append((self.scope, self.session, self.segment, time.time(),
                             active, walked, *point, *(direction or (None, None)),
                             heading, course, forward_heading, flags))

    def event(self, kind, details):
        self.events.append((self.scope, self.session, time.time(), kind,
                            json.dumps(details, allow_nan=False)))

    def flush(self, metadata, *, force=False, wall=None):
        wall = time.time() if wall is None else wall
        if not self.session or (not force and wall - self.flushed_at < 5):
            return
        with closing(self.connect()) as db, db:
            db.executemany('INSERT INTO navigation_samples '
                           '(scope,session,segment,recorded,active,walked,x,y,z,dx,dy,'
                           'heading,course,forward_heading,flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', self.samples)
            db.executemany('INSERT INTO navigation_events(scope,session,recorded,kind,details) '
                           'VALUES (?,?,?,?,?)', self.events)
            db.execute('INSERT INTO navigation_state VALUES (?,?,?,?,?) ON CONFLICT(scope) DO UPDATE SET '
                       'session=excluded.session,segment=excluded.segment,updated=excluded.updated,'
                       'metadata=excluded.metadata',
                       (self.scope, self.session, self.segment, wall, json.dumps(metadata, allow_nan=False)))
        self.samples.clear()
        self.events.clear()
        self.flushed_at = wall
