use std::{
    fs::{self, File},
    io::{ErrorKind, Read},
    path::PathBuf,
    time::{Duration, SystemTime},
};

use anyhow::Context;
use log::{info, warn};
use sha2::{Digest, Sha256};
use tempfile::TempDir;

/// Prefix of the temporary directories impeller writes archives into.
const TMP_PREFIX: &str = ".tmp-";

/// Whether a string is a well-formed archive hash (a lowercase hex sha256).
pub fn is_valid_sha256(hash: &str) -> bool {
    hash.len() == 64 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// A temporary location for an archive, removed when dropped.
pub struct TmpPack {
    dir: TempDir,
}

impl TmpPack {
    pub fn path(&self) -> PathBuf {
        self.dir.path().join("pack.tgz")
    }

    /// The sha256 of the archive as a lowercase hex string, or `None` if there
    /// is no archive (impeller only creates it if packing succeeded).
    pub fn sha256(&self) -> anyhow::Result<Option<String>> {
        let path = self.path();
        let mut file = match File::open(&path) {
            Ok(file) => file,
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
            Err(e) => Err(e).with_context(|| format!("failed to open {}", path.display()))?,
        };

        let mut hasher = Sha256::new();
        let mut buf = vec![0; 1024 * 1024];
        loop {
            let n = file
                .read(&mut buf)
                .with_context(|| format!("failed to read {}", path.display()))?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
        }

        let hash = hasher
            .finalize()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        Ok(Some(hash))
    }
}

/// An archive impeller created whose hash has been checked.
pub struct Pack {
    pub sha256: String,
    pub tmp: TmpPack,
}

/// Archives created by `lake pack`, content-addressed as `{sha256}.tgz`.
pub struct PackStore {
    dir: PathBuf,
}

impl PackStore {
    /// Open the store. The dir is only created if `create` is set (i.e. if
    /// packing is enabled). Otherwise, a missing dir is treated as empty.
    pub fn new(dir: PathBuf, create: bool) -> anyhow::Result<Self> {
        if create {
            fs::create_dir_all(&dir)
                .with_context(|| format!("failed to create {}", dir.display()))?;
        }
        // Impeller is given paths in here, so they should be absolute.
        // A missing dir may fail to canonicalize.
        let resolved = match dir.canonicalize() {
            Err(e) if !create && e.kind() == ErrorKind::NotFound => std::path::absolute(&dir),
            result => result,
        };
        let dir = resolved.with_context(|| format!("failed to resolve {}", dir.display()))?;
        Ok(Self { dir })
    }

    fn path(&self, sha256: &str) -> PathBuf {
        self.dir.join(format!("{sha256}.tgz"))
    }

    /// The archive with a hash, if it exists. Invalid hashes have no archive.
    pub fn get(&self, sha256: &str) -> Option<PathBuf> {
        if !is_valid_sha256(sha256) {
            return None;
        }
        let path = self.path(sha256);
        path.is_file().then_some(path)
    }

    /// A fresh temporary location inside the pack dir for impeller to write an
    /// archive to. Being on the same file system, the archive can then be
    /// moved into place atomically by [`Self::put`].
    pub fn tmp(&self) -> anyhow::Result<TmpPack> {
        let dir = tempfile::Builder::new()
            .prefix(TMP_PREFIX)
            .tempdir_in(&self.dir)
            .with_context(|| format!("failed to create temporary dir in {}", self.dir.display()))?;
        Ok(TmpPack { dir })
    }

    /// Move an archive into place. An existing archive with the same hash has
    /// the same content and is replaced, which also restarts its max age.
    pub fn put(&self, pack: &Pack) -> anyhow::Result<()> {
        if !is_valid_sha256(&pack.sha256) {
            anyhow::bail!("invalid archive hash {:?}", pack.sha256);
        }
        let archive = pack.tmp.path();
        let path = self.path(&pack.sha256);
        fs::rename(&archive, &path)
            .with_context(|| format!("failed to move {} to {}", archive.display(), path.display()))
    }

    /// Remove archives (and leftover temporary dirs) last modified more than
    /// `max_age` ago.
    pub fn cleanup(&self, max_age: Duration) -> anyhow::Result<()> {
        let Some(cutoff) = SystemTime::now().checked_sub(max_age) else {
            return Ok(());
        };

        let entries = match fs::read_dir(&self.dir) {
            Ok(entries) => entries,
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
            Err(e) => Err(e).with_context(|| format!("failed to list {}", self.dir.display()))?,
        };

        for entry in entries {
            let entry = entry?;
            let path = entry.path();
            let name = entry.file_name();
            let name = name.to_string_lossy();
            let file_type = entry.file_type()?;

            let is_archive = file_type.is_file() && name.ends_with(".tgz");
            let is_tmp = file_type.is_dir() && name.starts_with(TMP_PREFIX);
            if !is_archive && !is_tmp {
                continue;
            }

            let modified = entry.metadata()?.modified()?;
            if modified >= cutoff {
                continue;
            }

            let result = if is_archive {
                fs::remove_file(&path)
            } else {
                fs::remove_dir_all(&path)
            };
            match result {
                Ok(()) => info!("Removed expired pack {}", path.display()),
                Err(e) => warn!("Failed to remove expired pack {}: {e}", path.display()),
            }
        }

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// sha256 of "archive"
    const HASH: &str = "0eb3e36bfb24dcd9bb1d1bece1531216b59539a8fde17ee80224af0653c92aa3";

    #[test]
    fn put_get_cleanup() {
        let dir = TempDir::new().unwrap();
        let store = PackStore::new(dir.path().to_path_buf(), true).unwrap();
        assert_eq!(store.get("../foo"), None);

        // No archive created.
        let tmp = store.tmp().unwrap();
        assert_eq!(tmp.sha256().unwrap(), None);

        fs::write(tmp.path(), "archive").unwrap();
        let sha256 = tmp.sha256().unwrap().unwrap();
        assert_eq!(sha256, HASH);
        assert_eq!(store.get(&sha256), None);

        let pack = Pack { sha256, tmp };
        store.put(&pack).unwrap();
        let path = dir
            .path()
            .canonicalize()
            .unwrap()
            .join(format!("{}.tgz", pack.sha256));
        assert_eq!(store.get(&pack.sha256), Some(path));

        store.cleanup(Duration::from_secs(3600)).unwrap();
        assert!(store.get(&pack.sha256).is_some());
        assert!(pack.tmp.dir.path().exists());

        store.cleanup(Duration::ZERO).unwrap();
        assert_eq!(store.get(&pack.sha256), None);
        assert!(!pack.tmp.dir.path().exists());
    }

    #[test]
    fn missing_dir_not_created() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("packs");
        let store = PackStore::new(path.clone(), false).unwrap();
        assert!(!path.exists());
        assert!(store.dir.is_absolute());
        assert_eq!(store.get(HASH), None);
        store.cleanup(Duration::ZERO).unwrap();
        assert!(!path.exists());
    }

    #[test]
    fn invalid_hash_is_rejected() {
        let dir = TempDir::new().unwrap();
        let store = PackStore::new(dir.path().to_path_buf(), true).unwrap();
        let tmp = store.tmp().unwrap();
        fs::write(tmp.path(), "archive").unwrap();
        let pack = Pack {
            sha256: "../../evil".to_string(),
            tmp,
        };
        assert!(store.put(&pack).is_err());
    }
}
