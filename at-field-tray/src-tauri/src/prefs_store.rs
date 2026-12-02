//! Durable UI preferences: `<app local data dir>\prefs.json`.
//!
//! WebView2's localStorage is not durable on this fleet: its LevelDB log is
//! reopened and appended to after a torn record, and every later write is
//! dropped at the next start ("dropping N bytes; Corruption: checksum
//! mismatch" in `EBWebView\Default\Local Storage\leveldb\LOG`). That is why
//! a theme picked on Demeter never survived a restart. The page keeps
//! localStorage as its synchronous cache and mirrors every preference here;
//! see `src/lib/persist.ts` for the reconcile rule.
//!
//! The file is a flat JSON object of string -> string, rewritten whole on
//! every change via a temp file + rename, so a crash leaves either the old
//! or the new file, never a torn one.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use serde::Serialize;
use tauri::{AppHandle, Manager};

static LOCK: Mutex<()> = Mutex::new(());

/// Hard cap so a runaway caller cannot grow the file without bound.
const MAX_VALUE_BYTES: usize = 256 * 1024;

#[derive(Serialize)]
pub struct DiskPrefs {
    exists: bool,
    values: BTreeMap<String, String>,
}

fn prefs_path(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app
        .path()
        .app_local_data_dir()
        .map_err(|e| format!("app_local_data_dir: {e}"))?;
    Ok(dir.join("prefs.json"))
}

fn read_map(path: &Path) -> (bool, BTreeMap<String, String>) {
    match std::fs::read(path) {
        Ok(bytes) => (true, serde_json::from_slice(&bytes).unwrap_or_default()),
        Err(_) => (false, BTreeMap::new()),
    }
}

fn write_map(path: &Path, map: &BTreeMap<String, String>) -> Result<(), String> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("create {dir:?}: {e}"))?;
    }
    let tmp = path.with_extension("json.tmp");
    let body = serde_json::to_vec_pretty(map).map_err(|e| e.to_string())?;
    std::fs::write(&tmp, body).map_err(|e| format!("write {tmp:?}: {e}"))?;
    // std::fs::rename replaces an existing target on Windows (MoveFileExW
    // with MOVEFILE_REPLACE_EXISTING).
    std::fs::rename(&tmp, path).map_err(|e| format!("rename -> {path:?}: {e}"))
}

#[tauri::command]
pub fn prefs_load(app: AppHandle) -> Result<DiskPrefs, String> {
    let path = prefs_path(&app)?;
    let _g = LOCK.lock().unwrap_or_else(|p| p.into_inner());
    let (exists, values) = read_map(&path);
    Ok(DiskPrefs { exists, values })
}

#[tauri::command]
pub fn prefs_set(app: AppHandle, key: String, value: Option<String>) -> Result<(), String> {
    if !key.starts_with("atfield.") {
        return Err(format!("refusing non-atfield key {key:?}"));
    }
    if value.as_ref().map_or(false, |v| v.len() > MAX_VALUE_BYTES) {
        return Err(format!("value for {key:?} over {MAX_VALUE_BYTES} bytes"));
    }
    let path = prefs_path(&app)?;
    let _g = LOCK.lock().unwrap_or_else(|p| p.into_inner());
    let (_, mut map) = read_map(&path);
    let changed = match value {
        Some(v) => map.insert(key, v.clone()).as_deref() != Some(v.as_str()),
        None => map.remove(&key).is_some(),
    };
    // Always create the file on the first call (seeding marks it "exists").
    if changed || !path.exists() {
        write_map(&path, &map)?;
    }
    Ok(())
}
