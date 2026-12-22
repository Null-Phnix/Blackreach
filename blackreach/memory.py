"""
Blackreach Memory System

Two types of memory:
1. SessionMemory - Lives only during one run (in RAM)
2. PersistentMemory - Survives across runs (SQLite database)

This allows the agent to:
- Remember what it downloaded (don't re-download)
- Remember sites that worked well
- Learn from past failures
"""

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from blackreach.checkpoint_guard import CheckpointBusyError, CheckpointChangedError, file_claim
from blackreach.private_files import private_database

# =============================================================================
# SESSION MEMORY (RAM only - dies when program ends)
# =============================================================================

_ACTION_NAMES = frozenset({
    "click", "link", "type", "input", "search", "enter", "press", "press_key",
    "scroll", "navigate", "go", "goto", "visit", "back", "wait", "download",
})


def _legacy_checkpoint_id(row: sqlite3.Row) -> str:
    """Identify every field of the exact pre-revision snapshot without rewriting it."""
    data = json.dumps(dict(row), sort_keys=True, separators=(",", ":")).encode("utf-8")
    # Match the 128-bit shape of modern checkpoint IDs, including when a
    # navigation failure preserves a legacy row for another gateway attempt.
    return hashlib.sha256(b"blackreach-legacy-checkpoint-v1\0" + data).hexdigest()[:32]


def _checkpoint_history(actions: list) -> list:
    """Whitelist the fields needed to describe earlier attempts after a restart."""
    if not isinstance(actions, list) or not all(isinstance(item, dict) for item in actions):
        raise ValueError("Invalid checkpoint action history")
    summaries = []
    for item in actions:
        name = item.get("action")
        skipped = item.get("skipped") is True
        summaries.append({
            "action": name if isinstance(name, str) and name in _ACTION_NAMES else "unknown",
            "skipped": skipped,
            "success": item.get("success") is True and not skipped and not item.get("error"),
        })
    return summaries


@dataclass
class SessionMemory:
    """
    Short-term memory for the current run.

    This is fast (in RAM) but temporary.
    Used for: recent actions, current session state

    Can be serialized to JSON for session resume.
    """
    downloaded_files: List[str] = field(default_factory=list)
    downloaded_urls: List[str] = field(default_factory=list)
    visited_urls: List[str] = field(default_factory=list)
    actions_taken: List[Dict[str, Any]] = field(default_factory=list)
    failures: List[str] = field(default_factory=list)
    action_count: int = 0
    action_count_estimated: bool = False
    download_hashes: Dict[str, str] = field(default_factory=dict)

    def add_download(self, filename: str, url: str = "", *, file_hash: str = ""):
        """Keep source history separate from the current files and their digests."""
        if filename not in self.downloaded_files:
            self.downloaded_files.append(filename)
        if file_hash:
            self.download_hashes[filename] = file_hash
        else:
            self.download_hashes.pop(filename, None)
        if url and url not in self.downloaded_urls:
            self.downloaded_urls.append(url)

    def add_visit(self, url: str, max_urls: int = 500):
        """Record a visited URL (no duplicates, with limit to prevent memory issues)."""
        if url not in self.visited_urls:
            self.visited_urls.append(url)
            # Prevent unbounded growth - keep only recent URLs
            if len(self.visited_urls) > max_urls:
                self.visited_urls = self.visited_urls[-max_urls:]

    def add_action(self, action: Dict[str, Any], max_actions: int = 200, *, counted: bool = False):
        """Record an action taken (with limit to prevent memory issues)."""
        self.actions_taken.append(action)
        if not counted:
            self.action_count += 1
        # Prevent unbounded growth - keep only recent actions
        if len(self.actions_taken) > max_actions:
            self.actions_taken = self.actions_taken[-max_actions:]

    def add_failure(self, error: str):
        """Record a failure."""
        self.failures.append(error)

    def get_history(self, n: int = 5) -> str:
        """Get last n actions as a string for the LLM."""
        recent = self.actions_taken[-n:] if self.actions_taken else []
        return "\n".join([f"- {a.get('action', 'unknown')}: {a}" for a in recent])

    @property
    def last_failure(self) -> str:
        """Get the most recent failure message."""
        return self.failures[-1] if self.failures else "None"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary for JSON storage."""
        return {
            "downloaded_files": self.downloaded_files,
            "download_hashes": self.download_hashes,
            "downloaded_urls": self.downloaded_urls,
            "visited_urls": self.visited_urls,
            "actions_taken": self.actions_taken,
            "failures": self.failures,
            "action_count": self.action_count,
            "action_count_estimated": self.action_count_estimated,
        }

    def checkpoint_dict(self) -> Dict[str, Any]:
        """Keep progress but omit model notes, action arguments and raw error details."""
        return {
            "downloaded_files": self.downloaded_files,
            "download_hashes": self.download_hashes,
            "downloaded_urls": self.downloaded_urls,
            "visited_urls": self.visited_urls,
            "actions_taken": _checkpoint_history(self.actions_taken),
            "failures": ["Previous attempt failed"] * len(self.failures),
            "action_count": self.action_count,
            "action_count_estimated": self.action_count_estimated,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SessionMemory":
        """Restore from dictionary."""
        hashes = data.get("download_hashes", {})
        if not isinstance(hashes, dict) or not all(isinstance(v, str) for v in hashes.values()):
            raise ValueError("Invalid checkpoint download hashes")
        for field_name in ("downloaded_files", "downloaded_urls"):
            values = data.get(field_name, [])
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError(f"Invalid checkpoint {field_name}")
        return cls(
            downloaded_files=data.get("downloaded_files", []),
            download_hashes=hashes,
            downloaded_urls=data.get("downloaded_urls", []),
            visited_urls=data.get("visited_urls", []),
            actions_taken=data.get("actions_taken", []),
            failures=data.get("failures", []),
            action_count=data.get("action_count", len(data.get("actions_taken", []))),
            action_count_estimated=data.get("action_count_estimated", "action_count" not in data),
        )


# =============================================================================
# PERSISTENT MEMORY (SQLite - survives across runs)
# =============================================================================

class PersistentMemory:
    """
    Long-term memory stored in SQLite.

    This survives program restarts. Used for:
    - Tracking all downloads ever (deduplication)
    - Remembering which sites work well
    - Learning from failures
    """

    def __init__(self, db_path: Path = None):
        """
        Initialize the database.

        Args:
            db_path: Where to store the database file.
                     Defaults to ./memory.db
        """
        self.db_path = db_path or Path("./memory.db")
        self._memory_claim = threading.Lock()
        self._lock_database = None if str(self.db_path) == ":memory:" else Path(self.db_path).resolve()
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self):
        """Create database tables if they don't exist."""
        # The database is opened by the path that was judged, with every link resolved.
        self._conn = sqlite3.connect(private_database(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row  # Access columns by name

        cursor = self._conn.cursor()

        # Table: Downloads
        # Tracks every file we've ever downloaded
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                url TEXT,
                source_site TEXT,
                goal TEXT,
                file_hash TEXT,
                file_size INTEGER,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Table: Visits
        # Tracks every URL we've visited
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                title TEXT,
                goal TEXT,
                success BOOLEAN DEFAULT 1,
                visited_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Table: Site Patterns
        # Remembers what works on each site
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS site_patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain TEXT NOT NULL,
                pattern_type TEXT,
                pattern_data TEXT,
                success_count INTEGER DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(domain, pattern_type, pattern_data)
            )
        """)

        # Table: Failures
        # Tracks errors so we can learn from them
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT,
                action TEXT,
                error_message TEXT,
                goal TEXT,
                failed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Table: Sessions
        # Tracks each run of the agent
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goal TEXT,
                start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                end_time TIMESTAMP,
                steps_taken INTEGER DEFAULT 0,
                downloads_count INTEGER DEFAULT 0,
                success BOOLEAN
            )
        """)

        # Table: Session State (for resume functionality)
        # Stores serialized session state for interrupted sessions
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS session_state (
                session_id INTEGER PRIMARY KEY,
                goal TEXT NOT NULL,
                current_step INTEGER DEFAULT 0,
                current_url TEXT,
                status TEXT DEFAULT 'running',
                memory_json TEXT,
                start_url TEXT,
                max_steps INTEGER DEFAULT 50,
                saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id) REFERENCES sessions(id)
            )
        """)

        # P0-PERF: Add indexes for frequently queried columns
        # These significantly speed up lookups for has_downloaded(), has_visited(), etc.
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_downloads_url ON downloads(url)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_downloads_file_hash ON downloads(file_hash)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_visits_url ON visits(url)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_site_patterns_domain ON site_patterns(domain)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_failures_url ON failures(url)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_session_state_status ON session_state(status)
        """)

        self._conn.commit()

    # -------------------------------------------------------------------------
    # Download Tracking
    # -------------------------------------------------------------------------

    def add_download(
        self,
        filename: str,
        url: str = "",
        source_site: str = "",
        goal: str = "",
        file_hash: str = "",
        file_size: int = 0
    ):
        """Record a downloaded file."""
        cursor = self._conn.cursor()
        cursor.execute("""
            INSERT INTO downloads (filename, url, source_site, goal, file_hash, file_size)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (filename, url, source_site, goal, file_hash, file_size))
        self._conn.commit()

    def has_downloaded(self, url: str = "", file_hash: str = "") -> bool:
        """
        Check if we've already downloaded something.

        Can check by URL or by file hash (content fingerprint).
        """
        cursor = self._conn.cursor()

        if file_hash:
            cursor.execute("SELECT 1 FROM downloads WHERE file_hash = ?", (file_hash,))
        elif url:
            cursor.execute("SELECT 1 FROM downloads WHERE url = ?", (url,))
        else:
            return False

        return cursor.fetchone() is not None

    def find_downloads(self, url: str = "", file_hash: str = "") -> List[Dict]:
        """Return download rows matching a URL or content hash."""
        cursor = self._conn.cursor()
        if file_hash:
            cursor.execute(
                "SELECT filename, url, file_hash FROM downloads WHERE file_hash = ?",
                (file_hash,),
            )
        elif url:
            cursor.execute(
                "SELECT filename, url, file_hash FROM downloads WHERE url = ?",
                (url,),
            )
        else:
            return []
        return [dict(row) for row in cursor.fetchall()]

    def get_downloads(self, limit: int = 100) -> List[Dict]:
        """Get recent downloads."""
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT * FROM downloads
            ORDER BY downloaded_at DESC
            LIMIT ?
        """, (limit,))
        return [dict(row) for row in cursor.fetchall()]

    # -------------------------------------------------------------------------
    # Visit Tracking
    # -------------------------------------------------------------------------

    def add_visit(self, url: str, title: str = "", goal: str = "", success: bool = True):
        """Record a visited URL."""
        cursor = self._conn.cursor()
        cursor.execute("""
            INSERT INTO visits (url, title, goal, success)
            VALUES (?, ?, ?, ?)
        """, (url, title, goal, success))
        self._conn.commit()

    def has_visited(self, url: str) -> bool:
        """Check if we've visited a URL before."""
        cursor = self._conn.cursor()
        cursor.execute("SELECT 1 FROM visits WHERE url = ?", (url,))
        return cursor.fetchone() is not None

    def get_visits_for_domain(self, domain: str, limit: int = 50) -> List[Dict]:
        """Get visits to a specific domain."""
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT * FROM visits
            WHERE url LIKE ?
            ORDER BY visited_at DESC
            LIMIT ?
        """, (f"%{domain}%", limit))
        return [dict(row) for row in cursor.fetchall()]

    # -------------------------------------------------------------------------
    # Site Patterns (Learning what works)
    # -------------------------------------------------------------------------

    def record_pattern(
        self,
        domain: str,
        pattern_type: str,
        pattern_data: str,
        success: bool = True
    ):
        """
        Record a pattern that worked (or didn't) on a site.

        Examples:
            pattern_type="search_selector", pattern_data="input#search"
            pattern_type="download_selector", pattern_data="a.pdf-link"
        """
        cursor = self._conn.cursor()

        # Try to update existing pattern
        if success:
            cursor.execute("""
                INSERT INTO site_patterns (domain, pattern_type, pattern_data, success_count)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(domain, pattern_type, pattern_data)
                DO UPDATE SET success_count = success_count + 1, last_used = CURRENT_TIMESTAMP
            """, (domain, pattern_type, pattern_data))
        else:
            cursor.execute("""
                INSERT INTO site_patterns (domain, pattern_type, pattern_data, fail_count)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(domain, pattern_type, pattern_data)
                DO UPDATE SET fail_count = fail_count + 1, last_used = CURRENT_TIMESTAMP
            """, (domain, pattern_type, pattern_data))

        self._conn.commit()

    def get_best_patterns(self, domain: str, pattern_type: str, limit: int = 5) -> List[str]:
        """
        Get patterns that have worked well on a domain.

        Returns patterns sorted by success rate.
        """
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT pattern_data,
                   success_count,
                   fail_count,
                   (success_count * 1.0 / (success_count + fail_count + 1)) as success_rate
            FROM site_patterns
            WHERE domain = ? AND pattern_type = ?
            ORDER BY success_rate DESC, success_count DESC
            LIMIT ?
        """, (domain, pattern_type, limit))

        return [row["pattern_data"] for row in cursor.fetchall()]

    # -------------------------------------------------------------------------
    # Failure Tracking
    # -------------------------------------------------------------------------

    def add_failure(self, url: str, action: str, error: str, goal: str = ""):
        """Record a failure for future learning."""
        cursor = self._conn.cursor()
        cursor.execute("""
            INSERT INTO failures (url, action, error_message, goal)
            VALUES (?, ?, ?, ?)
        """, (url, action, error, goal))
        self._conn.commit()

    def get_common_failures(self, domain: str = "", limit: int = 10) -> List[Dict]:
        """Get common failure patterns."""
        cursor = self._conn.cursor()

        if domain:
            cursor.execute("""
                SELECT action, error_message, COUNT(*) as count
                FROM failures
                WHERE url LIKE ?
                GROUP BY action, error_message
                ORDER BY count DESC
                LIMIT ?
            """, (f"%{domain}%", limit))
        else:
            cursor.execute("""
                SELECT action, error_message, COUNT(*) as count
                FROM failures
                GROUP BY action, error_message
                ORDER BY count DESC
                LIMIT ?
            """, (limit,))

        return [dict(row) for row in cursor.fetchall()]

    # -------------------------------------------------------------------------
    # Session Tracking
    # -------------------------------------------------------------------------

    def start_session(self, goal: str) -> int:
        """Start a new session, returns session ID."""
        cursor = self._conn.cursor()
        cursor.execute("""
            INSERT INTO sessions (goal)
            VALUES (?)
        """, (goal,))
        self._conn.commit()
        return cursor.lastrowid

    @contextmanager
    def resume_guard(self, session_id: int):
        """Allow only one local owner to navigate and act on a checkpoint at a time."""
        if self._lock_database is not None:
            with file_claim(self._lock_database, session_id):
                yield
            return
        if not self._memory_claim.acquire(blocking=False):
            raise CheckpointBusyError("Another caller is resuming this session.")
        try:
            yield
        finally:
            self._memory_claim.release()

    def _checkpoint_row(self, session_id: int) -> Optional[sqlite3.Row]:
        """Use the same complete row for a legacy read and its later comparison."""
        return self._conn.execute(
            "SELECT * FROM session_state WHERE session_id = ?", (session_id,)
        ).fetchone()

    def _begin_checkpoint_write(self, session_id: int, expected: Optional[str]) -> None:
        """Pin the compare-and-write transaction only for the short SQLite update."""
        if expected is None:
            return
        self._conn.execute("BEGIN IMMEDIATE")
        row = self._checkpoint_row(session_id)
        if row is not None:
            try:
                data = json.loads(row["memory_json"] or "{}")
                if isinstance(data, dict):
                    actual = data["checkpoint_id"] if "checkpoint_id" in data else _legacy_checkpoint_id(row)
                    if actual == expected:
                        return
            except (TypeError, ValueError):
                # A damaged replacement is also a different snapshot. Preserve it.
                pass
        raise CheckpointChangedError("The checkpoint changed during this run.")

    def end_session(
        self, session_id: int, steps: int, downloads: int, success: bool, *,
        expected_checkpoint_id: Optional[str] = None, clear_checkpoint: bool = False,
    ):
        """Finish the session and retire its checkpoint in a single transaction."""
        with self._conn:
            self._begin_checkpoint_write(session_id, expected_checkpoint_id)
            self._conn.execute("""
                UPDATE sessions
                SET end_time = CURRENT_TIMESTAMP,
                    steps_taken = ?,
                    downloads_count = ?,
                    success = ?
                WHERE id = ?
            """, (steps, downloads, success, session_id))
            if clear_checkpoint:
                self._conn.execute("DELETE FROM session_state WHERE session_id = ?", (session_id,))

    def get_sessions(self, limit: int = 50) -> List[Dict]:
        """Get recent sessions with their stats.

        Returns:
            List of session dicts with id, goal, success, steps, downloads, duration
        """
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT
                id,
                goal,
                start_time,
                end_time,
                steps_taken,
                downloads_count,
                success
            FROM sessions
            ORDER BY start_time DESC
            LIMIT ?
        """, (limit,))
        return [dict(row) for row in cursor.fetchall()]

    def get_session_by_id(self, session_id: int) -> Optional[Dict]:
        """Get a specific session by ID."""
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT
                id,
                goal,
                start_time,
                end_time,
                steps_taken,
                downloads_count,
                success
            FROM sessions
            WHERE id = ?
        """, (session_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

    # -------------------------------------------------------------------------
    # Stats
    # -------------------------------------------------------------------------

    def get_stats(self) -> Dict:
        """Get overall memory stats."""
        cursor = self._conn.cursor()

        cursor.execute("SELECT COUNT(*) FROM downloads")
        total_downloads = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM visits")
        total_visits = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM sessions")
        total_sessions = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM failures")
        total_failures = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(DISTINCT domain) FROM site_patterns")
        known_domains = cursor.fetchone()[0]

        return {
            "total_downloads": total_downloads,
            "total_visits": total_visits,
            "total_sessions": total_sessions,
            "total_failures": total_failures,
            "known_domains": known_domains,
            "db_path": str(self.db_path)
        }

    def get_detailed_stats(self) -> Dict:
        """Get detailed analytics about agent performance.

        Returns:
            Dict with detailed stats including success rate, average steps,
            top download sources, and session performance metrics.
        """
        cursor = self._conn.cursor()
        stats = self.get_stats()

        # Session success rate
        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) as successful
            FROM sessions
            WHERE end_time IS NOT NULL
        """)
        row = cursor.fetchone()
        if row and row[0] > 0:
            stats["session_success_rate"] = round(row[1] / row[0] * 100, 1)
            stats["completed_sessions"] = row[0]
            stats["successful_sessions"] = row[1]
        else:
            stats["session_success_rate"] = 0.0
            stats["completed_sessions"] = 0
            stats["successful_sessions"] = 0

        # Average steps per session
        cursor.execute("""
            SELECT AVG(steps_taken), AVG(downloads_count)
            FROM sessions
            WHERE end_time IS NOT NULL AND steps_taken > 0
        """)
        row = cursor.fetchone()
        stats["avg_steps_per_session"] = round(row[0], 1) if row and row[0] else 0.0
        stats["avg_downloads_per_session"] = round(row[1], 1) if row and row[1] else 0.0

        # Top download sources
        cursor.execute("""
            SELECT source_site, COUNT(*) as count
            FROM downloads
            WHERE source_site != ''
            GROUP BY source_site
            ORDER BY count DESC
            LIMIT 5
        """)
        stats["top_sources"] = [{"site": row[0], "count": row[1]} for row in cursor.fetchall()]

        # Recent session performance (last 10)
        cursor.execute("""
            SELECT goal, success, steps_taken, downloads_count
            FROM sessions
            WHERE end_time IS NOT NULL
            ORDER BY end_time DESC
            LIMIT 10
        """)
        stats["recent_sessions"] = [
            {
                "goal": row[0][:50] + "..." if len(row[0]) > 50 else row[0],
                "success": bool(row[1]),
                "steps": row[2],
                "downloads": row[3]
            }
            for row in cursor.fetchall()
        ]

        # Total file size downloaded
        cursor.execute("SELECT SUM(file_size) FROM downloads WHERE file_size > 0")
        total_size = cursor.fetchone()[0] or 0
        if total_size > 1024 * 1024 * 1024:  # GB
            stats["total_downloaded_size"] = f"{total_size / (1024**3):.2f} GB"
        elif total_size > 1024 * 1024:  # MB
            stats["total_downloaded_size"] = f"{total_size / (1024**2):.1f} MB"
        elif total_size > 1024:  # KB
            stats["total_downloaded_size"] = f"{total_size / 1024:.0f} KB"
        else:
            stats["total_downloaded_size"] = f"{total_size} bytes"

        return stats

    # -------------------------------------------------------------------------
    # Session State (Resume functionality)
    # -------------------------------------------------------------------------

    def save_session_state(
        self,
        session_id: int,
        goal: str,
        current_step: int,
        current_url: str,
        session_memory: "SessionMemory",
        start_url: str = "",
        max_steps: int = 50,
        status: str = "paused",
        *,
        requirements: Optional[Dict[str, Any]] = None,
        completion_plan: Optional[Dict[str, Any]] = None,
        expected_checkpoint_id: Optional[str] = None,
    ) -> str:
        """
        Save session state and return a fresh revision ID for this checkpoint.

        Args:
            session_id: The session ID
            goal: The original goal
            current_step: Current step number
            current_url: Current page URL
            session_memory: SessionMemory instance to serialize
            start_url: The start URL for the session
            max_steps: Maximum steps allowed
            status: Session status (paused, interrupted, etc.)
        """
        cursor = self._conn.cursor()
        # Keep the revision in the same SQLite row as the progress it names.
        # It identifies an exact save, not a permission to read or resume it.
        checkpoint_id = uuid.uuid4().hex
        payload = {**session_memory.checkpoint_dict(), "checkpoint_id": checkpoint_id}
        if completion_plan is not None:
            payload["completion_plan"] = completion_plan
            payload["requirements"] = requirements
        elif requirements is not None:
            raise ValueError("Cannot save run requirements without the resolved plan")
        memory_json = json.dumps(payload)

        with self._conn:
            self._begin_checkpoint_write(session_id, expected_checkpoint_id)
            cursor.execute("""
                INSERT OR REPLACE INTO session_state
                (session_id, goal, current_step, current_url, status, memory_json, start_url, max_steps, saved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (session_id, goal, current_step, current_url, status, memory_json, start_url, max_steps))
        return checkpoint_id

    def load_session_state(self, session_id: int) -> Optional[Dict[str, Any]]:
        """
        Load session state for resume.

        Returns:
            Dict with session state or None if not found
        """
        row = self._checkpoint_row(session_id)
        if not row:
            return None

        memory_data = json.loads(row["memory_json"]) if row["memory_json"] else {}
        if not isinstance(memory_data, dict):
            raise ValueError("Invalid session checkpoint")
        if "checkpoint_id" in memory_data:
            revision = memory_data["checkpoint_id"]
            if not isinstance(revision, str) or len(revision) != 32 or any(c not in "0123456789abcdef" for c in revision):
                raise ValueError("Invalid checkpoint ID")
        if "completion_plan" in memory_data or "requirements" in memory_data:
            if "requirements" not in memory_data or not isinstance(memory_data.get("completion_plan"), dict):
                raise ValueError("Incomplete checkpoint requirements")
        # Project old snapshots through the same boundary before any history
        # reaches a resumed model. A read alone never rewrites the saved row.
        memory = SessionMemory.from_dict(memory_data)
        memory.actions_taken = _checkpoint_history(memory.actions_taken)
        if not isinstance(memory.failures, list):
            raise ValueError("Invalid checkpoint failure history")
        memory.failures = ["Previous attempt failed"] * len(memory.failures)
        if "download_hashes" not in memory_data and memory.downloaded_files:
            # Older checkpoints kept separate filename and URL lists. Only trust
            # a unique digest from the saved sources, never the current bytes alone.
            names = set(memory.downloaded_files)
            candidates: Dict[str, set] = {}
            for url in memory.downloaded_urls:
                for record in self.find_downloads(url=url):
                    name, digest = record["filename"], record["file_hash"]
                    if name in names and digest:
                        candidates.setdefault(name, set()).add(digest)
            memory.download_hashes = {
                name: next(iter(values)) for name, values in candidates.items() if len(values) == 1
            }
        return {
            "session_id": row["session_id"],
            "goal": row["goal"],
            "current_step": row["current_step"],
            "current_url": row["current_url"],
            "status": row["status"],
            "session_memory": memory,
            "checkpoint_id": memory_data.get("checkpoint_id"),
            **({"legacy_checkpoint_id": _legacy_checkpoint_id(row)} if "checkpoint_id" not in memory_data else {}),
            "requirements": memory_data.get("requirements"),
            "completion_plan": memory_data.get("completion_plan"),
            "start_url": row["start_url"],
            "max_steps": row["max_steps"],
            "saved_at": row["saved_at"],
        }

    def get_resumable_sessions(self, limit: int = 10) -> List[Dict]:
        """
        Get list of sessions that can be resumed.

        Returns sessions with status 'paused' or 'interrupted'.
        """
        cursor = self._conn.cursor()
        cursor.execute("""
            SELECT ss.session_id, ss.goal, ss.current_step, ss.status, ss.saved_at, ss.max_steps,
                   ss.memory_json, s.downloads_count, s.start_time
            FROM session_state ss
            JOIN sessions s ON ss.session_id = s.id
            WHERE ss.status IN ('paused', 'interrupted')
            ORDER BY ss.saved_at DESC
            LIMIT ?
        """, (limit,))

        sessions = []
        for row in cursor.fetchall():
            entry = dict(row)
            try:
                snapshot = json.loads(entry.pop("memory_json"))
                if isinstance(snapshot, dict):
                    revision = snapshot.get("checkpoint_id")
                    if isinstance(revision, str) and len(revision) == 32:
                        entry["checkpoint_id"] = revision
                    files = snapshot.get("downloaded_files")
                    if isinstance(files, list):
                        entry["downloads_count"] = len(files)
            except (TypeError, ValueError):
                entry["checkpoint_error"] = "unreadable"
            sessions.append(entry)
        return sessions

    def mark_session_completed(self, session_id: int) -> None:
        """Mark a session state as completed (removes from resumable list)."""
        cursor = self._conn.cursor()
        cursor.execute("""
            UPDATE session_state
            SET status = 'completed'
            WHERE session_id = ?
        """, (session_id,))
        self._conn.commit()

    def delete_session_state(self, session_id: int) -> None:
        """Delete session state (after successful completion)."""
        cursor = self._conn.cursor()
        cursor.execute("DELETE FROM session_state WHERE session_id = ?", (session_id,))
        self._conn.commit()

    def close(self):
        """Close the database connection."""
        if self._conn:
            self._conn.close()
            self._conn = None

    def __del__(self):
        """Ensure database connection is closed on garbage collection."""
        self.close()

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensures connection is closed."""
        self.close()
        return False
