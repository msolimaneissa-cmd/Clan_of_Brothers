//! Shared database handle.
//!
//! Mirrors the Python `SharedConnection` contract: **one** serialized writer
//! with bounded wait (warn after 5 s, hard fail at 30 s), `BEGIN IMMEDIATE`
//! for every write transaction, WAL on the file, and a clean
//! `wal_checkpoint(TRUNCATE)` on shutdown. The mutex provides the same
//! serialization guarantee without cross-thread cursor sharing.

use rusqlite::Connection;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

/// Storage error surface.
#[derive(Debug, thiserror::Error)]
pub enum StorageError {
    #[error("sqlite failure: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("connection lock timed out after {0:?}")]
    LockTimeout(Duration),
    #[error("connection poisoned by a panic in another task")]
    Poisoned,
    #[error("migration failure: {0}")]
    Migration(#[from] crate::migrate::MigrationError),
    #[error("validation failed: {0}")]
    Validation(String),
}

impl<T> From<PoisonError<T>> for StorageError {
    fn from(_: PoisonError<T>) -> Self {
        StorageError::Poisoned
    }
}

impl StorageError {
    /// Convenience conversion for raw rusqlite errors.
    pub fn sql(e: rusqlite::Error) -> Self {
        StorageError::Sqlite(e)
    }
}

/// Hard cap for any single lock acquisition (Python: 30 s).
const LOCK_HARD_TIMEOUT: Duration = Duration::from_secs(30);

/// Serialized writer connection, shared by every repository call.
pub struct Db {
    conn: Mutex<Connection>,
    path: PathBuf,
}

impl Db {
    /// Opens (and PRAGMA-initializes) the bot database file.
    pub fn open(path: &Path) -> Result<Self, StorageError> {
        let conn = crate::schema::open_with_pragmas(path)?;
        Ok(Self {
            conn: Mutex::new(conn),
            path: path.to_path_buf(),
        })
    }

    /// Path backing this handle.
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Acquires the writer lock with the hard 30 s timeout.
    pub fn lock(&self) -> Result<LockGuard<'_>, StorageError> {
        let start = Instant::now();
        loop {
            match self.conn.try_lock() {
                Ok(guard) => {
                    let waited = start.elapsed();
                    if waited > Duration::from_secs(5) {
                        tracing::warn!("database lock contention took {:?}", waited);
                    }
                    return Ok(LockGuard { inner: guard });
                }
                Err(std::sync::TryLockError::WouldBlock) => {
                    if start.elapsed() >= LOCK_HARD_TIMEOUT {
                        return Err(StorageError::LockTimeout(start.elapsed()));
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(std::sync::TryLockError::Poisoned(_)) => return Err(StorageError::Poisoned),
            }
        }
    }

    /// Runs a read-only operation under the writer lock.
    pub fn with_conn<T>(
        &self,
        f: impl FnOnce(&Connection) -> Result<T, StorageError>,
    ) -> Result<T, StorageError> {
        let guard = self.lock()?;
        f(&guard)
    }

    /// Runs `f` inside a single `BEGIN IMMEDIATE` transaction; commits on
    /// `Ok`, rolls back on `Err` or panic-safety via guard.
    pub fn with_tx<T>(
        &self,
        f: impl FnOnce(&rusqlite::Transaction<'_>) -> Result<T, StorageError>,
    ) -> Result<T, StorageError> {
        let mut guard = self.lock()?;
        let tx = guard
            .inner
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let out = f(&tx)?;
        tx.commit()?;
        Ok(out)
    }

    /// Blocking checkpoint + close (shutdown path). After this call the
    /// handle must not be used again.
    pub fn checkpoint_and_close(self) -> Result<(), StorageError> {
        let mut guard = self.conn.lock()?;
        guard.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
        // take ownership of the connection to close it cleanly
        let conn = std::mem::replace(
            &mut *guard,
            rusqlite::Connection::open_in_memory().map_err(StorageError::sql)?,
        );
        if let Err((_, e)) = conn.close() {
            return Err(StorageError::Sqlite(e));
        }
        Ok(())
    }
}

impl std::fmt::Debug for Db {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Db").field("path", &self.path).finish()
    }
}

/// Held writer lock.
pub struct LockGuard<'a> {
    inner: MutexGuard<'a, Connection>,
}

impl std::ops::Deref for LockGuard<'_> {
    type Target = Connection;
    fn deref(&self) -> &Connection {
        &self.inner
    }
}

impl std::ops::DerefMut for LockGuard<'_> {
    fn deref_mut(&mut self) -> &mut Connection {
        &mut self.inner
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn transactions_are_atomic() {
        let dir = TempDir::new().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        db.with_conn(|c| {
            c.execute_batch("CREATE TABLE n (v INTEGER)")?;
            Ok(())
        })
        .unwrap();
        db.with_tx(|tx| {
            tx.execute("INSERT INTO n (v) VALUES (1)", [])?;
            Ok(())
        })
        .unwrap();
        let n: i64 = db
            .with_conn(|c| {
                c.query_row("SELECT COUNT(*) FROM n", [], |r| r.get(0))
                    .map_err(StorageError::sql)
            })
            .unwrap();
        assert_eq!(n, 1);
        // rollback path
        let err: StorageError = db
            .with_tx(|tx| -> Result<i64, StorageError> {
                tx.execute("INSERT INTO n (v) VALUES (2)", [])?;
                Err(StorageError::Validation("abort".into()))
            })
            .unwrap_err();
        assert!(matches!(err, StorageError::Validation(_)));
        let n: i64 = db
            .with_conn(|c| {
                c.query_row("SELECT COUNT(*) FROM n", [], |r| r.get(0))
                    .map_err(StorageError::sql)
            })
            .unwrap();
        assert_eq!(n, 1, "rolled back");
    }

    #[test]
    fn checkpoint_close_is_clean() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("c.db");
        let db = Db::open(&path).unwrap();
        db.with_conn(|c| {
            c.execute_batch("CREATE TABLE x (id INTEGER)")?;
            Ok(())
        })
        .unwrap();
        db.checkpoint_and_close().unwrap();
        assert!(Db::open(&path).is_ok(), "re-open after close");
    }
}
