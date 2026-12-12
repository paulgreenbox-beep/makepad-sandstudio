//! Bounded hand-off to the standalone Makepad save dialog.
use crate::artifact_path::open_artifact;
#[cfg(windows)]
use crate::artifact_path::opened_artifact_path;
use crate::remote_client::Session;
use crate::runtime_paths::{RuntimePaths, StorageReservation, is_reparse, valid_data_root};
use makepad_widgets::makepad_platform::makepad_micro_serde::{DeJson, JsonValue, SerJson};
use makepad_widgets::makepad_platform::makepad_network::digest::Sha256;
use std::{
    env,
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const REQUEST_LIMIT: usize = 1024 * 1024;
const RESPONSE_LIMIT: u64 = 4 * 1024;
const EXECUTABLE_LIMIT: u64 = 256 * 1024 * 1024;
const SUGGESTED_FILENAME: &str = "document.docx";

#[derive(Clone)]
pub(super) struct DocumentTarget {
    pub session: Session,
    pub document_id: String,
    pub revision: String,
}

pub(super) struct ExplorerFolder {
    pub id: String,
    pub label: String,
    pub files: Vec<crate::remote_client::SavedFile>,
}

pub(super) struct SaveSelection {
    pub target: DocumentTarget,
    pub filename: String,
}

pub(super) enum ExplorerOutcome {
    Pending,
    Finished(Option<SaveSelection>),
}

pub(super) struct ExplorerDialog {
    target: Option<DocumentTarget>,
    child: Option<Child>,
    executable_pin: Option<ExecutablePin>,
    reservation: Option<ExplorerReservation>,
    response: PathBuf,
}

impl ExplorerDialog {
    pub fn start(
        target: Option<DocumentTarget>,
        folders: Vec<ExplorerFolder>,
        stopping: &AtomicBool,
    ) -> Result<Self, String> {
        let request = request_body(target.as_ref(), folders)?;
        let (executable, executable_pin) = pin_executable()?;
        let proof = RuntimePaths::resolve()?.proof("explorer-dialogs")?;
        let reservation =
            StorageReservation::reserve(&proof, request.len() as u64 + RESPONSE_LIMIT)?;
        let transaction = create_transaction(&proof)?;
        let request_path = transaction.join("request.json");
        let response = transaction.join("response.json");
        OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&request_path)
            .and_then(|mut file| file.write_all(request.as_bytes()))
            .map_err(|error| format!("Could not write the MSS Explorer request: {error}"))?;
        if stopping.load(Ordering::Acquire) {
            return Err("Desktop is closing".into());
        }
        let child = Command::new(executable)
            .arg("--request")
            .arg(&request_path)
            .arg("--response")
            .arg(&response)
            .env_remove("MAKEPAD_REMOTE")
            .env_remove("MAKEPAD_HIDE_WINDOWS")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|error| format!("Could not open MSS Explorer: {error}"))?;
        Ok(Self {
            target,
            child: Some(child),
            executable_pin: Some(executable_pin),
            reservation: Some(ExplorerReservation(reservation)),
            response,
        })
    }

    pub fn target(&self) -> Option<&DocumentTarget> {
        self.target.as_ref()
    }

    fn settle_reservation(&mut self) {
        if let Some(reservation) = self.reservation.take()
            && let Err(error) = std::thread::Builder::new()
                .name("mss-explorer-quota".into())
                .spawn(move || reservation.release())
        {
            crate::remote_client::report_shutdown_error(format_args!(
                "MSS · Could not settle Explorer storage reservation: {error}"
            ));
        }
    }

    pub fn poll(&mut self) -> Result<ExplorerOutcome, String> {
        let child = self
            .child
            .as_mut()
            .ok_or("MSS Explorer has already finished")?;
        let Some(exit) = child
            .try_wait()
            .map_err(|error| format!("Could not observe MSS Explorer exit: {error}"))?
        else {
            return Ok(ExplorerOutcome::Pending);
        };
        self.child = None;
        self.settle_reservation();
        if !exit.success() {
            return Err(format!(
                "MSS Explorer exited without a confirmed choice ({exit})"
            ));
        }
        let Some(target) = self.target.take() else {
            return Ok(ExplorerOutcome::Finished(None));
        };
        let Some(filename) = read_response(&self.response, &target.session.id)? else {
            return Ok(ExplorerOutcome::Finished(None));
        };
        Ok(ExplorerOutcome::Finished(Some(SaveSelection {
            target,
            filename,
        })))
    }
}

// The shared reservation survives any loss of the producer's exit observation.
struct ExplorerReservation(Option<StorageReservation>);

impl ExplorerReservation {
    fn release(mut self) {
        drop(self.0.take());
    }
}

impl Drop for ExplorerReservation {
    fn drop(&mut self) {
        if let Some(reservation) = self.0.take() {
            reservation.retain();
        }
    }
}

impl Drop for ExplorerDialog {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            // Signal only the child returned by Command and observe its exit off the UI thread.
            let pin = self.executable_pin.take();
            let reservation = self.reservation.take();
            let _ = child.kill();
            let cleanup = std::thread::Builder::new()
                .name("mss-explorer-cleanup".into())
                .spawn(move || {
                    let _pin = pin;
                    let deadline = Instant::now() + Duration::from_secs(2);
                    while Instant::now() < deadline {
                        match child.try_wait() {
                            Ok(Some(_)) => {
                                if let Some(reservation) = reservation {
                                    reservation.release();
                                }
                                return;
                            }
                            Ok(None) => std::thread::sleep(Duration::from_millis(25)),
                            Err(_) => break,
                        }
                    }
                    crate::remote_client::report_shutdown_error(format_args!(
                        "MSS · CLEANUP_PENDING · MSS Explorer exit was not confirmed"
                    ));
                });
            if let Err(error) = cleanup {
                crate::remote_client::report_shutdown_error(format_args!(
                    "MSS · CLEANUP_PENDING · Could not observe MSS Explorer exit: {error}"
                ));
            }
        }
    }
}

fn request_body(
    target: Option<&DocumentTarget>,
    folders: Vec<ExplorerFolder>,
) -> Result<String, String> {
    if folders.len() > 32 || folders.iter().any(|folder| folder.files.len() > 256) {
        return Err("The MSS Explorer folder list exceeds its limit".into());
    }
    if let Some(target) = target
        && !matches!(folders.as_slice(), [folder] if folder.id == target.session.id)
    {
        return Err("MSS Explorer save folder does not match the owned app".into());
    }
    let folders = folders
        .into_iter()
        .map(|folder| {
            let files = folder
                .files
                .into_iter()
                .map(|file| {
                    JsonValue::Object(
                        [
                            ("filename".into(), JsonValue::String(file.filename)),
                            ("size_bytes".into(), JsonValue::U64(file.size_bytes)),
                        ]
                        .into(),
                    )
                })
                .collect();
            JsonValue::Object(
                [
                    ("id".into(), JsonValue::String(folder.id)),
                    ("label".into(), JsonValue::String(folder.label)),
                    ("files".into(), JsonValue::Array(files)),
                ]
                .into(),
            )
        })
        .collect();
    let selected = target.map_or(JsonValue::Null, |target| {
        JsonValue::String(target.session.id.clone())
    });
    let request = JsonValue::Object(
        [
            ("version".into(), JsonValue::U64(1)),
            (
                "mode".into(),
                JsonValue::String(if target.is_some() { "save" } else { "browse" }.into()),
            ),
            ("folders".into(), JsonValue::Array(folders)),
            ("selected_folder_id".into(), selected),
            (
                "suggested_filename".into(),
                JsonValue::String(SUGGESTED_FILENAME.into()),
            ),
        ]
        .into(),
    )
    .serialize_json();
    if request.len() > REQUEST_LIMIT {
        return Err("The MSS Explorer request exceeds its byte limit".into());
    }
    Ok(request)
}

fn read_response(path: &Path, app_id: &str) -> Result<Option<String>, String> {
    let file = match open_artifact(path) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(format!("Cannot read the MSS Explorer choice: {error}")),
    };
    let metadata = file.metadata().map_err(|error| error.to_string())?;
    if !metadata.is_file() || is_reparse(&metadata) || metadata.len() > RESPONSE_LIMIT {
        return Err("MSS Explorer choice is not a bounded regular file".into());
    }
    #[cfg(windows)]
    {
        let parent = path.parent().ok_or("Invalid MSS Explorer response path")?;
        if opened_artifact_path(&file).map_err(|error| error.to_string())?
            != fs::canonicalize(parent)
                .map_err(|error| error.to_string())?
                .join("response.json")
        {
            return Err("MSS Explorer choice resolved outside its transaction".into());
        }
    }
    let mut body = String::new();
    file.take(RESPONSE_LIMIT + 1)
        .read_to_string(&mut body)
        .map_err(|error| format!("Cannot decode the MSS Explorer choice: {error}"))?;
    parse_response(&body, app_id)
}

fn parse_response(body: &str, app_id: &str) -> Result<Option<String>, String> {
    if body.len() as u64 > RESPONSE_LIMIT {
        return Err("MSS Explorer choice exceeds its byte limit".into());
    }
    let response = JsonValue::deserialize_json_strict(body)
        .map_err(|_| "MSS Explorer returned invalid JSON")?;
    let fields = response
        .as_object()
        .ok_or("MSS Explorer choice must be an object")?;
    let get = |key| response.get(key).and_then(JsonValue::as_str);
    if response.get("version").and_then(JsonValue::as_u64) != Some(1) {
        return Err("MSS Explorer choice has an unsupported version".into());
    }
    if get("status") == Some("cancelled") && fields.len() == 2 {
        return Ok(None);
    }
    if get("status") != Some("selected") || fields.len() != 4 || get("folder_id") != Some(app_id) {
        return Err("MSS Explorer choice is not bound to the original App ID".into());
    }
    let filename = get("filename")
        .filter(|name| valid_filename(name))
        .ok_or("MSS Explorer returned an invalid DOCX filename")?;
    Ok(Some(filename.into()))
}

fn valid_filename(name: &str) -> bool {
    let Some((stem, extension)) = name.rsplit_once('.') else {
        return false;
    };
    if name.len() > 120
        || !extension.eq_ignore_ascii_case("docx")
        || stem.is_empty()
        || stem.starts_with('.')
        || stem.ends_with('.')
        || !stem
            .chars()
            .all(|character| character.is_alphanumeric() || matches!(character, '_' | '-' | '.'))
    {
        return false;
    }
    let base = stem
        .split('.')
        .next()
        .unwrap_or_default()
        .to_ascii_uppercase();
    !matches!(base.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        && !base
            .strip_prefix("COM")
            .or_else(|| base.strip_prefix("LPT"))
            .is_some_and(|suffix| {
                matches!(
                    suffix,
                    "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
                )
            })
}

fn create_transaction(proof: &Path) -> Result<PathBuf, String> {
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    let time = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|error| error.to_string())?;
    let path = proof.join(format!(
        "{}-{}-{}",
        std::process::id(),
        time.as_nanos(),
        SEQUENCE.fetch_add(1, Ordering::Relaxed)
    ));
    fs::create_dir(&path)
        .map_err(|error| format!("Cannot create an MSS Explorer transaction: {error}"))?;
    Ok(path)
}

struct ExecutablePin {
    _file: File,
    _ancestors: Vec<File>,
}

fn pin_executable() -> Result<(PathBuf, ExecutablePin), String> {
    let path = env::var_os("MSS_EXPLORER_EXE")
        .map(PathBuf::from)
        .filter(|path| valid_data_root(path))
        .ok_or("Set MSS_EXPLORER_EXE to an approved absolute MSS Explorer executable")?;
    let expected = env::var("MSS_EXPLORER_SHA256")
        .ok()
        .filter(|value| value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .ok_or("Set MSS_EXPLORER_SHA256 to the approved executable digest")?;
    #[cfg(windows)]
    if !path
        .extension()
        .and_then(|part| part.to_str())
        .is_some_and(|extension| extension.eq_ignore_ascii_case("exe"))
    {
        return Err("MSS Explorer must identify the approved native executable".into());
    }
    let mut ancestors = Vec::new();
    for part in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
        let metadata = fs::symlink_metadata(part).map_err(|error| error.to_string())?;
        if is_reparse(&metadata) {
            return Err("MSS Explorer executable path contains a reparse point".into());
        }
        if part == path || part.parent().is_none() {
            continue;
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            let directory = OpenOptions::new()
                .access_mode(0x80) // FILE_READ_ATTRIBUTES
                .share_mode(3) // FILE_SHARE_READ | FILE_SHARE_WRITE
                .custom_flags(0x02200000) // FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT
                .open(part)
                .map_err(|error| format!("Cannot pin MSS Explorer parent: {error}"))?;
            let metadata = directory.metadata().map_err(|error| error.to_string())?;
            if !metadata.is_dir() || is_reparse(&metadata) {
                return Err("MSS Explorer parent is not a regular directory".into());
            }
            ancestors.push(directory);
        }
    }
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.share_mode(1).custom_flags(0x00200000);
    }
    let mut file = options
        .open(&path)
        .map_err(|error| format!("Cannot pin MSS Explorer: {error}"))?;
    let metadata = file.metadata().map_err(|error| error.to_string())?;
    if !metadata.is_file() || is_reparse(&metadata) || metadata.len() > EXECUTABLE_LIMIT {
        return Err("MSS Explorer is not an approved regular executable".into());
    }
    #[cfg(windows)]
    {
        use std::path::{Component, Prefix};
        let opened = opened_artifact_path(&file).map_err(|error| error.to_string())?;
        if !matches!(opened.components().next(),
                Some(Component::Prefix(prefix)) if matches!(prefix.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)))
            || opened != fs::canonicalize(&path).map_err(|error| error.to_string())?
        {
            return Err("MSS Explorer executable path changed during admission".into());
        }
    }
    let mut digest = Sha256::new();
    let mut remaining = metadata.len();
    let mut buffer = [0; 65536];
    while remaining > 0 {
        let length = remaining.min(buffer.len() as u64) as usize;
        file.read_exact(&mut buffer[..length])
            .map_err(|error| error.to_string())?;
        digest.update(&buffer[..length]);
        remaining -= length as u64;
    }
    if file
        .read(&mut buffer[..1])
        .map_err(|error| error.to_string())?
        != 0
    {
        return Err("MSS Explorer executable size changed during admission".into());
    }
    let actual: String = digest
        .finalise()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    if !actual.eq_ignore_ascii_case(&expected) {
        return Err("MSS Explorer executable does not match its approved SHA-256".into());
    }
    Ok((
        path,
        ExecutablePin {
            _file: file,
            _ancestors: ancestors,
        },
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn choice_is_bound_to_the_owning_app_and_a_new_simple_filename() {
        let choice = |folder: &str, name: &str| {
            parse_response(
                &format!(
                    r#"{{"version":1,"status":"selected","folder_id":"{folder}","filename":"{name}"}}"#
                ),
                "owned",
            )
        };
        assert_eq!(
            choice("owned", "Пример-1.docx").unwrap().as_deref(),
            Some("Пример-1.docx")
        );
        assert!(choice("neighbour", "Пример-1.docx").is_err());
        for name in [
            "../x.docx",
            "out:side.docx",
            "NUL.docx",
            "LPT¹.docx",
            "x..docx",
            "x.xlsx",
            "space .docx",
        ] {
            assert!(choice("owned", name).is_err(), "{name}");
        }
        assert_eq!(
            parse_response(r#"{"version":1,"status":"cancelled"}"#, "owned").unwrap(),
            None
        );
        assert!(
            parse_response(
                r#"{"version":1,"status":"cancelled","filename":"x.docx"}"#,
                "owned"
            )
            .is_err()
        );
        assert!(parse_response(&" ".repeat(4097), "owned").is_err());
    }

    #[test]
    fn save_request_cannot_include_a_second_or_different_folder() {
        let session = crate::remote_client::owned_session_fixture();
        let target = DocumentTarget {
            session: session.clone(),
            document_id: "1".into(),
            revision: "4".into(),
        };
        let folder = |id: &str| ExplorerFolder {
            id: id.into(),
            label: "Writer".into(),
            files: Vec::new(),
        };
        assert!(request_body(Some(&target), vec![folder("another")]).is_err());
        assert!(request_body(Some(&target), vec![folder(&session.id), folder("another")]).is_err());
        let body = request_body(Some(&target), vec![folder(&session.id)]).unwrap();
        let request = JsonValue::deserialize_json_strict(&body).unwrap();
        assert_eq!(
            request
                .get("selected_folder_id")
                .and_then(JsonValue::as_str),
            Some(session.id.as_str())
        );
    }
}
