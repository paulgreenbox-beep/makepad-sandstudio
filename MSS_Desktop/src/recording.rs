use crate::artifact_path::open_artifact;
#[cfg(windows)]
use crate::artifact_path::opened_artifact_path;
use crate::runtime_paths::StorageReservation;
use makepad_widgets::makepad_platform::makepad_micro_serde::{DeJson, JsonValue, SerJson};
use makepad_widgets::makepad_platform::makepad_network::digest::{Sha256, sha256_hash};
use std::{
    collections::{HashMap, HashSet},
    fs::{self, File, Metadata, OpenOptions},
    io::{self, Read, Write},
    path::{Component, Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{Instant, SystemTime, UNIX_EPOCH},
};

const ACTIONS: &str = "actions.jsonl";
const DESCRIPTION: &str = "description.md";
const MANIFEST: &str = "manifest.json";
const MAX_PNG: usize = 16 * 1024 * 1024;
const MAX_TREE: usize = 2 * 1024 * 1024;
const MAX_ENTRY: usize = 512 * 1024;
const MAX_LOG: usize = 8 * 1024 * 1024;
const LOG_LIMIT_ERROR: &str = "Recording event or log exceeds the size limit";
const MAX_EVIDENCE: usize = 64 * 1024 * 1024;
const MAX_SCREENSHOTS: u64 = 128;
const MAX_DESCRIPTION: usize = 4096;
static NEXT_DIRECTORY: AtomicU64 = AtomicU64::new(0);

#[derive(Default)]
pub struct Evidence {
    pub png: Option<Vec<u8>>,
    pub tree: Option<String>,
    pub errors: Vec<String>,
}

impl Evidence {
    fn file_bytes(&self) -> Option<usize> {
        let png = self
            .png
            .as_ref()
            .filter(|png| validate_png(png).is_ok())
            .map(Vec::len);
        let tree = self
            .tree
            .as_ref()
            .filter(|tree| tree.len() <= MAX_TREE)
            .map(String::len);
        match (png, tree) {
            (None, None) => None,
            (png, tree) => Some(png.unwrap_or(0) + tree.unwrap_or(0)),
        }
    }
}

#[derive(Clone, Copy, Default)]
pub struct ExportOptions {
    pub text: bool,
    pub frames: bool,
    pub tree: bool,
}

pub struct HandoffFile {
    pub name: String,
    pub bytes: Vec<u8>,
}

pub struct HandoffPackage {
    pub directory: PathBuf,
    pub manifest: String,
    pub description: String,
    pub actions: String,
    pub files: Vec<HandoffFile>,
}

pub struct Recording {
    pub directory: PathBuf,
    pub active: bool,
    identity: Identity,
    log: Option<File>,
    started: Instant,
    sequence: u64,
    log_bytes: usize,
    log_hasher: Sha256,
    evidence_bytes: usize,
    next_screenshot: u64,
    missed_entries: u64,
    final_log_sha256: Option<[u8; 32]>,
    frames: Vec<RecordedFile>,
    trees: Vec<RecordedFile>,
}

struct RecordedFile {
    name: String,
    len: usize,
    sha256: [u8; 32],
}

impl RecordedFile {
    fn new(name: &str, bytes: &[u8]) -> Self {
        Self {
            name: name.into(),
            len: bytes.len(),
            sha256: sha256_hash(bytes),
        }
    }
}

struct Identity {
    app_id: String,
    pid: u64,
    window: u64,
}

impl Identity {
    fn new(app_id: &str, pid: u64, window: u64) -> Result<Self, String> {
        if pid == 0
            || !app_id.strip_prefix("app_").is_some_and(|suffix| {
                suffix.len() == 32
                    && suffix
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            })
        {
            return Err("Invalid recording app identity".into());
        }
        Ok(Self {
            app_id: app_id.into(),
            pid,
            window,
        })
    }

    fn fields(&self) -> HashMap<String, JsonValue> {
        fields([
            ("app_id", self.app_id.as_str().into()),
            ("pid", self.pid.into()),
            ("window", self.window.into()),
        ])
    }
}

impl Recording {
    pub fn start(
        root: &Path,
        app_id: &str,
        pid: u64,
        window: u64,
        before: Evidence,
    ) -> Result<Self, String> {
        Self::start_with_space(
            root,
            app_id,
            pid,
            window,
            before,
            configured_storage_floor()?,
            available_storage,
        )
    }

    fn start_with_space(
        root: &Path,
        app_id: &str,
        pid: u64,
        window: u64,
        before: Evidence,
        minimum_free_bytes: u64,
        measure: impl FnOnce(&Path) -> io::Result<u64>,
    ) -> Result<Self, String> {
        let identity = Identity::new(app_id, pid, window)?;
        // The first journal entry can include per-file write failures.
        let bytes = (before.file_bytes().unwrap_or(0) + MAX_ENTRY) as u64;
        check_storage_headroom(root, minimum_free_bytes, bytes, measure)?;
        let _reservation = StorageReservation::reserve(root, bytes)?;
        let directory = output_dir(root, "recording")?;
        let log = new_file(&directory.join(ACTIONS))?;
        let mut recording = Self {
            directory,
            active: true,
            identity,
            log: Some(log),
            started: Instant::now(),
            sequence: 0,
            log_bytes: 0,
            log_hasher: Sha256::new(),
            evidence_bytes: 0,
            next_screenshot: 1,
            missed_entries: 0,
            final_log_sha256: None,
            frames: Vec::new(),
            trees: Vec::new(),
        };
        let evidence = recording.save_evidence(before, "before");
        recording.append("start", evidence, false)?;
        Ok(recording)
    }

    pub fn action(
        &mut self,
        input: JsonValue,
        outcome: &str,
        observation: Option<JsonValue>,
    ) -> Result<(), String> {
        self.action_with_space(input, outcome, observation, check_recording_headroom)
    }

    fn action_with_space(
        &mut self,
        input: JsonValue,
        outcome: &str,
        observation: Option<JsonValue>,
        check_space: impl FnOnce(&Path, u64) -> Result<(), String>,
    ) -> Result<(), String> {
        self.require_active()?;
        let mut entry = fields([("input", input), ("outcome", outcome.into())]);
        if let Some(observation) = observation {
            entry.insert("observation".into(), observation);
        }
        let line = self.event_line("action", entry);
        let _reservation = if let Ok(line) = &line {
            let bytes = line.len() as u64;
            match check_space(&self.directory, bytes).and_then(|()| self.reserve_storage(bytes)) {
                Ok(reservation) => reservation,
                Err(error) => {
                    self.miss_entry();
                    return Err(error);
                }
            }
        } else {
            None
        };
        self.append_line(line, false)
    }

    pub fn screenshot(&mut self, png: &[u8]) -> Result<PathBuf, String> {
        self.screenshot_with_space(png, configured_storage_floor()?, available_storage)
    }

    fn screenshot_with_space(
        &mut self,
        png: &[u8],
        minimum_free_bytes: u64,
        measure: impl FnOnce(&Path) -> io::Result<u64>,
    ) -> Result<PathBuf, String> {
        self.require_active()?;
        if self.next_screenshot > MAX_SCREENSHOTS {
            return Err("Recording screenshot limit reached".into());
        }
        let name = format!("screenshot-{:06}.png", self.next_screenshot);
        let line = self.event_line("screenshot", fields([("png", name.as_str().into())]))?;
        check_storage_headroom(
            &self.directory,
            minimum_free_bytes,
            (png.len() + line.len()) as u64,
            measure,
        )?;
        if !self.log_line_fits(line.len(), false) {
            self.miss_entry();
            return Err(LOG_LIMIT_ERROR.into());
        }
        let _reservation = self.reserve_storage((png.len() + line.len()) as u64)?;
        self.next_screenshot += 1;
        let path = self.save_png(&name, png)?;
        self.append_line(Ok(line), false)?;
        Ok(path)
    }

    pub(super) fn is_complete(&self) -> bool {
        self.final_log_sha256.is_some()
    }

    pub fn finish(&mut self, after: Evidence, reason: &str) -> Result<(), String> {
        self.finish_with_space(after, reason, check_recording_headroom)
    }

    fn finish_with_space(
        &mut self,
        mut after: Evidence,
        reason: &str,
        check_space: impl FnOnce(&Path, u64) -> Result<(), String>,
    ) -> Result<(), String> {
        self.require_active()?;
        // Optional captures can consume the headroom needed by the terminal entry.
        let _reservation = if let Some(payload) = after.file_bytes() {
            let bytes = (payload + MAX_ENTRY) as u64;
            match check_space(&self.directory, bytes).and_then(|()| self.reserve_storage(bytes)) {
                Ok(reservation) => reservation,
                Err(error) => {
                    after.png = None;
                    after.tree = None;
                    after.errors.insert(0, error);
                    None
                }
            }
        } else {
            None
        };
        let mut entry = self.save_evidence(after, "after");
        entry.insert("reason".into(), limited_message(reason).into());
        entry.insert("missed_entries".into(), self.missed_entries.into());
        self.active = false;
        let result = self.append("finish", entry, true);
        self.log.take();
        result?;
        self.final_log_sha256 = Some(std::mem::take(&mut self.log_hasher).finalise());
        Ok(())
    }

    pub fn export(&self, description: &str, options: ExportOptions) -> Result<PathBuf, String> {
        self.export_with_space(
            description,
            options,
            configured_storage_floor()?,
            available_storage,
        )
    }

    fn export_with_space(
        &self,
        description: &str,
        options: ExportOptions,
        minimum_free_bytes: u64,
        measure: impl FnOnce(&Path) -> io::Result<u64>,
    ) -> Result<PathBuf, String> {
        let log_digest = self
            .final_log_sha256
            .ok_or("Finish the recording before exporting")?;
        if description.len() > MAX_DESCRIPTION || description.contains('\0') {
            return Err("Invalid recording description".into());
        }
        let root = self
            .directory
            .parent()
            .ok_or("Recording directory has no parent")?;
        let log = read_owned_file(&self.directory.join(ACTIONS), self.log_bytes)?;
        if log.len() != self.log_bytes || sha256_hash(&log) != log_digest {
            return Err("Recording action log changed".into());
        }
        let log = std::str::from_utf8(&log).map_err(|_| "Recording log is not UTF-8")?;
        let mut exported = Vec::with_capacity(log.len());
        for line in log.lines() {
            let entry = JsonValue::deserialize_json_strict(line)
                .map_err(|_| "Recording log contains an invalid entry")?;
            let entry = export_entry(entry, options)?;
            exported.extend(json_line(&entry)?);
        }
        if exported.len() > MAX_LOG {
            return Err("Export log exceeds the size limit".into());
        }
        let mut files = vec![
            HandoffFile {
                name: ACTIONS.into(),
                bytes: exported,
            },
            HandoffFile {
                name: DESCRIPTION.into(),
                bytes: description.as_bytes().to_vec(),
            },
        ];
        let mut evidence_remaining = self.evidence_bytes;
        if options.frames {
            self.export_files(&self.frames, MAX_PNG, &mut evidence_remaining, &mut files)?;
        }
        if options.tree {
            self.export_files(&self.trees, MAX_TREE, &mut evidence_remaining, &mut files)?;
        }
        files.sort_by(|left, right| left.name.cmp(&right.name));
        let mut manifest = self.identity.fields();
        manifest.extend(fields([
            ("schema_version", 1_u64.into()),
            ("status", "READY".into()),
            ("include_text", options.text.into()),
            ("include_frames", options.frames.into()),
            ("include_tree", options.tree.into()),
            (
                "files",
                JsonValue::Array(
                    files
                        .iter()
                        .map(|file| {
                            JsonValue::Object(fields([
                                ("name", file.name.as_str().into()),
                                ("bytes", (file.bytes.len() as u64).into()),
                                ("sha256", digest(&file.bytes).into()),
                            ]))
                        })
                        .collect(),
                ),
            ),
        ]));
        let manifest = json_line(&JsonValue::Object(manifest))?;
        let package_bytes = files
            .iter()
            .map(|file| file.bytes.len() as u64)
            .sum::<u64>()
            + manifest.len() as u64;
        check_storage_headroom(root, minimum_free_bytes, package_bytes, measure)?;
        let _reservation = StorageReservation::reserve(root, package_bytes)?;
        let directory = output_dir(root, "export")?;
        for file in &files {
            write_new(&directory.join(&file.name), &file.bytes)?;
        }
        write_new(&directory.join(MANIFEST), &manifest)?;
        Ok(directory)
    }

    fn reserve_storage(&self, bytes: u64) -> Result<Option<StorageReservation>, String> {
        let root = self
            .directory
            .parent()
            .ok_or("Recording directory has no parent")?;
        StorageReservation::reserve(root, bytes)
    }

    fn require_active(&self) -> Result<(), String> {
        if self.active {
            Ok(())
        } else {
            Err("Recording is closed".into())
        }
    }

    fn append(
        &mut self,
        event: &str,
        entry: HashMap<String, JsonValue>,
        terminal: bool,
    ) -> Result<(), String> {
        let line = self.event_line(event, entry);
        self.append_line(line, terminal)
    }

    fn event_line(
        &self,
        event: &str,
        mut entry: HashMap<String, JsonValue>,
    ) -> Result<Vec<u8>, String> {
        entry.extend(self.identity.fields());
        entry.extend(fields([
            ("event", event.into()),
            ("sequence", (self.sequence + 1).into()),
            ("utc_unix_ms", utc_ms().into()),
            (
                "elapsed_ms",
                (self.started.elapsed().as_millis() as u64).into(),
            ),
        ]));
        json_line(&JsonValue::Object(entry))
    }

    fn log_line_fits(&self, bytes: usize, terminal: bool) -> bool {
        let limit = if terminal {
            MAX_LOG
        } else {
            MAX_LOG - MAX_ENTRY
        };
        self.log_bytes + bytes <= limit
    }

    fn miss_entry(&mut self) {
        self.sequence += 1;
        self.missed_entries += 1;
    }

    fn append_line(&mut self, line: Result<Vec<u8>, String>, terminal: bool) -> Result<(), String> {
        let line = match line {
            Ok(line) if self.log_line_fits(line.len(), terminal) => line,
            _ => {
                self.miss_entry();
                return Err(LOG_LIMIT_ERROR.into());
            }
        };
        self.sequence += 1;
        let log = self.log.as_mut().ok_or("Recording log is closed")?;
        if let Err(error) = log.write_all(&line).and_then(|()| log.sync_data()) {
            self.active = false;
            self.log.take();
            return Err(format!("Write recording event: {error}"));
        }
        self.log_bytes += line.len();
        self.log_hasher.update(&line);
        Ok(())
    }

    fn save_evidence(&mut self, mut evidence: Evidence, phase: &str) -> HashMap<String, JsonValue> {
        let mut entry = HashMap::new();
        if let Some(png) = evidence.png {
            let name = format!("screenshot-{phase}.png");
            match self.save_png(&name, &png) {
                Ok(_) => {
                    entry.insert("png".into(), name.into());
                }
                Err(error) => evidence.errors.push(error),
            }
        }
        if let Some(tree) = evidence.tree {
            let name = format!("ui-{phase}.json");
            match self.save_file(&name, tree.as_bytes(), MAX_TREE, write_contents) {
                Ok(_) => {
                    self.trees.push(RecordedFile::new(&name, tree.as_bytes()));
                    entry.insert("tree".into(), name.into());
                }
                Err(error) => evidence.errors.push(error),
            }
        }
        if !evidence.errors.is_empty() {
            let errors = evidence
                .errors
                .iter()
                .take(16)
                .map(|error| limited_message(error).into())
                .collect();
            entry.insert("errors".into(), JsonValue::Array(errors));
            entry.insert("error_count".into(), (evidence.errors.len() as u64).into());
        }
        entry
    }

    fn save_png(&mut self, name: &str, png: &[u8]) -> Result<PathBuf, String> {
        validate_png(png)?;
        let path = self.save_file(name, png, MAX_PNG, write_contents)?;
        self.frames.push(RecordedFile::new(name, png));
        Ok(path)
    }

    fn save_file(
        &mut self,
        name: &str,
        bytes: &[u8],
        limit: usize,
        write: impl FnOnce(File, &[u8]) -> Result<(), String>,
    ) -> Result<PathBuf, String> {
        if bytes.len() > limit || self.evidence_bytes + bytes.len() > MAX_EVIDENCE {
            return Err(format!("Recording evidence exceeds its size limit: {name}"));
        }
        let path = self.directory.join(name);
        let file = new_file(&path)?;
        // A failed write or sync can leave this file in the recording.
        self.evidence_bytes += bytes.len();
        write(file, bytes)?;
        Ok(path)
    }

    fn export_files(
        &self,
        recorded: &[RecordedFile],
        limit: usize,
        remaining: &mut usize,
        files: &mut Vec<HandoffFile>,
    ) -> Result<(), String> {
        for evidence in recorded {
            let path = self.directory.join(&evidence.name);
            let bytes = read_owned_file(&path, limit.min(*remaining).min(evidence.len))?;
            if bytes.len() != evidence.len || sha256_hash(&bytes) != evidence.sha256 {
                return Err(format!("Recording evidence changed: {}", evidence.name));
            }
            *remaining -= bytes.len();
            files.push(HandoffFile {
                name: evidence.name.clone(),
                bytes,
            });
        }
        Ok(())
    }
}

impl HandoffPackage {
    pub fn matches_options(&self, options: ExportOptions) -> bool {
        let Ok(manifest) = JsonValue::deserialize_json_strict(&self.manifest) else {
            return false;
        };
        [
            ("include_text", options.text),
            ("include_frames", options.frames),
            ("include_tree", options.tree),
        ]
        .into_iter()
        .all(|(key, value)| manifest.get(key) == Some(&JsonValue::Bool(value)))
    }
}

pub fn prepare_handoff(directory: &Path) -> Result<HandoffPackage, String> {
    check_directory(directory)?;
    let valid_name = directory
        .file_name()
        .and_then(|name| name.to_str())
        .is_some_and(|name| {
            name.strip_prefix("export-").is_some_and(|suffix| {
                let parts = suffix.split('-').collect::<Vec<_>>();
                parts.len() == 3 && parts.iter().all(|part| part.parse::<u64>().is_ok())
            })
        });
    if !valid_name {
        return Err("Select a prepared recording export".into());
    }
    let manifest = read_text(&directory.join(MANIFEST), MAX_ENTRY)?;
    let header = JsonValue::deserialize_json_strict(&manifest)
        .map_err(|_| "Invalid recording export manifest")?;
    if header.get("schema_version").and_then(JsonValue::as_u64) != Some(1)
        || header.get("status").and_then(JsonValue::as_str) != Some("READY")
        || header.as_object().map(HashMap::len) != Some(9)
        || json_line(&header)? != manifest.as_bytes()
    {
        return Err("Invalid recording export manifest".into());
    }
    let identity = Identity::new(
        header
            .get("app_id")
            .and_then(JsonValue::as_str)
            .ok_or("Missing export App ID")?,
        header
            .get("pid")
            .and_then(JsonValue::as_u64)
            .ok_or("Missing export PID")?,
        header
            .get("window")
            .and_then(JsonValue::as_u64)
            .ok_or("Missing export window")?,
    )?;
    let flag = |key| match header.get(key) {
        Some(JsonValue::Bool(value)) => Ok(*value),
        _ => Err("Missing recording export privacy choice"),
    };
    let options = ExportOptions {
        text: flag("include_text")?,
        frames: flag("include_frames")?,
        tree: flag("include_tree")?,
    };
    let inventory = header
        .get("files")
        .and_then(JsonValue::as_array)
        .ok_or("Missing recording export inventory")?;
    if inventory.len() < 2 || inventory.len() as u64 > MAX_SCREENSHOTS + 6 {
        return Err("Invalid recording export inventory size".into());
    }
    let mut names = HashSet::new();
    let mut description = None;
    let mut actions = None;
    let mut files = Vec::new();
    let mut total = 0;
    for item in inventory {
        let name = item
            .get("name")
            .and_then(JsonValue::as_str)
            .ok_or("Missing export filename")?;
        let limit = export_file_limit(name, options).ok_or("Unapproved recording export file")?;
        let size = item
            .get("bytes")
            .and_then(JsonValue::as_u64)
            .and_then(|size| usize::try_from(size).ok())
            .ok_or("Invalid export file size")?;
        let sha256 = item
            .get("sha256")
            .and_then(JsonValue::as_str)
            .ok_or("Missing export file digest")?;
        if !names.insert(name) || size > limit || item.as_object().map(HashMap::len) != Some(3) {
            return Err("Invalid recording export file entry".into());
        }
        total += size;
        if total > MAX_EVIDENCE + MAX_LOG + MAX_DESCRIPTION {
            return Err("Recording export exceeds its total size limit".into());
        }
        let bytes = read_owned_file(&directory.join(name), size)?;
        if bytes.len() != size || digest(&bytes) != sha256 {
            return Err(format!("Recording export file changed: {name}"));
        }
        match name {
            ACTIONS => actions = Some(utf8(bytes)?),
            DESCRIPTION => description = Some(utf8(bytes)?),
            _ => {
                if name.ends_with(".png") {
                    validate_png(&bytes)?;
                } else {
                    let tree =
                        std::str::from_utf8(&bytes).map_err(|_| "Export tree is not UTF-8")?;
                    JsonValue::deserialize_json_strict(tree)
                        .map_err(|_| "Invalid recording export tree")?;
                }
                files.push(HandoffFile {
                    name: name.into(),
                    bytes,
                });
            }
        }
    }
    check_export_contents(directory, &names)?;
    let actions = actions.ok_or("Missing recording export actions")?;
    let description = description.ok_or("Missing recording export description")?;
    if description.contains('\0') {
        return Err("Invalid recording export description".into());
    }
    validate_export_actions(&actions, &identity, options, &names)?;
    Ok(HandoffPackage {
        directory: directory.to_path_buf(),
        manifest,
        description,
        actions,
        files,
    })
}

fn export_file_limit(name: &str, options: ExportOptions) -> Option<usize> {
    match name {
        ACTIONS => Some(MAX_LOG),
        DESCRIPTION => Some(MAX_DESCRIPTION),
        "ui-before.json" | "ui-after.json" if options.tree => Some(MAX_TREE),
        "screenshot-before.png" | "screenshot-after.png" if options.frames => Some(MAX_PNG),
        _ if options.frames => {
            let number = name.strip_prefix("screenshot-")?.strip_suffix(".png")?;
            let step = number.parse::<u64>().ok()?;
            (number.len() == 6
                && number.bytes().all(|byte| byte.is_ascii_digit())
                && (1..=MAX_SCREENSHOTS).contains(&step))
            .then_some(MAX_PNG)
        }
        _ => None,
    }
}

fn check_export_contents(directory: &Path, names: &HashSet<&str>) -> Result<(), String> {
    let mut count = 0;
    for entry in
        fs::read_dir(directory).map_err(|error| format!("List recording export: {error}"))?
    {
        let entry = entry.map_err(|error| format!("Read recording export entry: {error}"))?;
        let name = entry.file_name();
        if !name
            .to_str()
            .is_some_and(|name| name == MANIFEST || names.contains(name))
        {
            return Err("Unexpected file in recording export".into());
        }
        count += 1;
    }
    if count != names.len() + 1 {
        return Err("Recording export is incomplete".into());
    }
    Ok(())
}

fn validate_export_actions(
    actions: &str,
    identity: &Identity,
    options: ExportOptions,
    names: &HashSet<&str>,
) -> Result<(), String> {
    let identity = identity.fields();
    if actions.contains('\r') || !actions.ends_with('\n') {
        return Err("Recording export actions are not canonical JSON lines".into());
    }
    let mut previous = 0;
    let mut finished = false;
    let mut references = HashSet::new();
    for line in actions.lines() {
        let entry =
            JsonValue::deserialize_json_strict(line).map_err(|_| "Invalid export action")?;
        let event = entry.get("event").and_then(JsonValue::as_str);
        let sequence = entry
            .get("sequence")
            .and_then(JsonValue::as_u64)
            .ok_or("Missing action sequence")?;
        if finished
            || sequence <= previous
            || identity
                .iter()
                .any(|(name, value)| entry.get(name) != Some(value))
            || !(if previous == 0 {
                event == Some("start") && sequence == 1
            } else {
                matches!(event, Some("action" | "screenshot" | "finish"))
            })
            || entry != export_entry(entry.clone(), options)?
            || json_line(&entry)?.strip_suffix(b"\n") != Some(line.as_bytes())
        {
            return Err("Export action provenance or privacy check failed".into());
        }
        for key in ["png", "tree"] {
            if let Some(value) = entry.get(key) {
                let name = value.as_str().ok_or("Invalid export evidence reference")?;
                if !names.contains(name)
                    || !references.insert(name.to_owned())
                    || (key == "png" && !name.ends_with(".png"))
                    || (key == "tree" && !name.ends_with(".json"))
                {
                    return Err("Recording export evidence reference is inconsistent".into());
                }
            }
        }
        finished = event == Some("finish");
        previous = sequence;
    }
    if !finished || references.len() + 2 != names.len() {
        return Err("Recording export lacks a completed action log or its evidence".into());
    }
    Ok(())
}

fn digest(bytes: &[u8]) -> String {
    sha256_hash(bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn utf8(bytes: Vec<u8>) -> Result<String, String> {
    String::from_utf8(bytes).map_err(|_| "Recording export text is not UTF-8".into())
}

fn read_text(path: &Path, limit: usize) -> Result<String, String> {
    utf8(read_owned_file(path, limit)?)
}

pub fn screenshot(
    root: &Path,
    app_id: &str,
    pid: u64,
    window: u64,
    png: &[u8],
) -> Result<PathBuf, String> {
    screenshot_with_space(
        root,
        app_id,
        pid,
        window,
        png,
        configured_storage_floor()?,
        available_storage,
    )
}

fn screenshot_with_space(
    root: &Path,
    app_id: &str,
    pid: u64,
    window: u64,
    png: &[u8],
    minimum_free_bytes: u64,
    measure: impl FnOnce(&Path) -> io::Result<u64>,
) -> Result<PathBuf, String> {
    let identity = Identity::new(app_id, pid, window)?;
    validate_png(png)?;
    let mut manifest = identity.fields();
    manifest.extend(fields([
        ("png", "screenshot.png".into()),
        ("utc_unix_ms", utc_ms().into()),
    ]));
    let manifest = json_line(&JsonValue::Object(manifest))?;
    let bytes = (png.len() + manifest.len()) as u64;
    check_storage_headroom(root, minimum_free_bytes, bytes, measure)?;
    let _reservation = StorageReservation::reserve(root, bytes)?;
    let directory = output_dir(root, "capture")?;
    let path = directory.join("screenshot.png");
    write_new(&path, png)?;
    write_new(&directory.join(MANIFEST), &manifest)?;
    Ok(path)
}

fn fields<const N: usize>(entries: [(&str, JsonValue); N]) -> HashMap<String, JsonValue> {
    entries
        .into_iter()
        .map(|(key, value)| (key.into(), value))
        .collect()
}

fn utc_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.as_millis() as u64)
}

fn limited_message(value: &str) -> String {
    value.chars().take(512).collect()
}

fn json_line(value: &JsonValue) -> Result<Vec<u8>, String> {
    let mut line = value.serialize_json().into_bytes();
    if line.len() >= MAX_ENTRY {
        return Err("Recording JSON entry exceeds its size limit".into());
    }
    line.push(b'\n');
    Ok(line)
}

fn export_entry(entry: JsonValue, options: ExportOptions) -> Result<JsonValue, String> {
    let JsonValue::Object(mut entry) = entry else {
        return Err("Recording log entry is not an object".into());
    };
    if !options.text {
        entry.retain(|key, _| {
            matches!(
                key.as_str(),
                "event"
                    | "app_id"
                    | "pid"
                    | "window"
                    | "sequence"
                    | "utc_unix_ms"
                    | "elapsed_ms"
                    | "input"
                    | "outcome"
                    | "reason"
                    | "missed_entries"
                    | "error_count"
                    | "png"
                    | "tree"
            )
        });
        if let Some(input) = entry.remove("input") {
            entry.insert("input".into(), redacted_input(input));
        }
        for key in [
            "pid",
            "window",
            "sequence",
            "utc_unix_ms",
            "elapsed_ms",
            "missed_entries",
            "error_count",
        ] {
            if entry.get(key).is_some_and(|value| value.as_u64().is_none()) {
                return Err("Invalid recording metadata".into());
            }
        }
        for key in ["outcome", "reason"] {
            if let Some(value) = entry.get_mut(key)
                && !value.as_str().is_some_and(|value| {
                    matches!(
                        value,
                        "DISPATCHED"
                            | "REMOTE_ACKNOWLEDGED"
                            | "APP_CLOSED"
                            | "APP_FAILED_CLOSED"
                            | "VIEW_DETACHED"
                            | "DISCONNECT_UNVERIFIED"
                            | "APPLIED"
                            | "NOT_DISPATCHED"
                            | "OUTCOME_UNKNOWN"
                            | "STALE_GEOMETRY"
                            | "CONTROL_REQUIRED"
                            | "REMOTE_UNAVAILABLE"
                            | "STOPPED"
                            | "DETACHED"
                            | "CLOSED"
                            | "FAILED"
                            | "ERROR"
                    )
                })
            {
                *value = "REDACTED".into();
            }
        }
    }
    if !options.frames {
        entry.remove("png");
    }
    if !options.tree {
        entry.remove("tree");
    }
    Ok(JsonValue::Object(entry))
}

fn redacted_input(input: JsonValue) -> JsonValue {
    let JsonValue::Object(mut input) = input else {
        return JsonValue::Null;
    };
    input.retain(|key, value| match key.as_str() {
        "kind" => value.as_str().is_some_and(|kind| {
            matches!(kind, "click" | "drag" | "scroll" | "key" | "text" | "move")
        }),
        "x" | "y" | "x1" | "y1" | "dx" | "dy" | "b" | "steps" | "dispatch_utc_unix_ms" => {
            value.as_f64().is_some_and(f64::is_finite)
        }
        "ctrl" | "alt" | "shift" => matches!(value, JsonValue::Bool(_)),
        "phases" => value.as_array().is_some_and(|items| {
            items.len() <= 3
                && items.iter().all(|item| {
                    item.as_str().is_some_and(|phase| {
                        matches!(
                            phase,
                            "mouse_down" | "mouse_up" | "move" | "key_down" | "key_up"
                        )
                    })
                })
        }),
        _ => false,
    });
    JsonValue::Object(input)
}

fn validate_png(png: &[u8]) -> Result<(), String> {
    if png.len() > MAX_PNG
        || png.len() < 24
        || !png.starts_with(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
        || png[16..20] == [0; 4]
        || png[20..24] == [0; 4]
    {
        return Err("Recording capture is not a bounded PNG".into());
    }
    Ok(())
}

fn validate_path_shape(path: &Path) -> Result<(), String> {
    if !path.is_absolute() {
        return Err("Use an absolute recording directory".into());
    }
    for part in path.components() {
        match part {
            Component::ParentDir => return Err("Recording paths cannot traverse parents".into()),
            #[cfg(windows)]
            Component::Prefix(prefix) if !matches!(prefix.kind(), std::path::Prefix::Disk(_)) => {
                return Err("Use a local drive recording directory".into());
            }
            _ => {}
        }
    }
    Ok(())
}

fn is_reparse(metadata: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        metadata.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        metadata.file_type().is_symlink()
    }
}

fn check_directory(path: &Path) -> Result<(), String> {
    validate_path_shape(path)?;
    for part in path.ancestors() {
        let metadata = fs::symlink_metadata(part)
            .map_err(|error| format!("Read recording directory: {error}"))?;
        if !metadata.is_dir() || is_reparse(&metadata) {
            return Err("Recording directory contains an untrusted path".into());
        }
    }
    Ok(())
}

fn private_dir(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().mode(0o700).create(path)
    }
    #[cfg(not(unix))]
    {
        fs::create_dir(path)
    }
}

pub(super) fn check_recording_headroom(directory: &Path, payload_bytes: u64) -> Result<(), String> {
    check_storage_headroom(
        directory,
        configured_storage_floor()?,
        payload_bytes,
        available_storage,
    )
}

fn configured_storage_floor() -> Result<u64, String> {
    let configured = std::env::var_os("MSS_MIN_FREE_BYTES");
    storage_floor(configured.as_deref())
}

pub(super) fn check_storage_headroom(
    directory: &Path,
    minimum_free_bytes: u64,
    payload_bytes: u64,
    measure: impl FnOnce(&Path) -> io::Result<u64>,
) -> Result<(), String> {
    if minimum_free_bytes == 0 {
        return Ok(());
    }
    check_directory(directory)?;
    let free = measure(directory).map_err(|error| {
        format!("STORAGE_UNVERIFIED: Could not measure free space on the evidence volume: {error}")
    })?;
    if free.saturating_sub(payload_bytes) < minimum_free_bytes {
        return Err("STORAGE_PRESSURE: Too little free space on the evidence volume".into());
    }
    Ok(())
}

fn storage_floor(configured: Option<&std::ffi::OsStr>) -> Result<u64, String> {
    let Some(configured) = configured else {
        return Ok(0);
    };
    configured
        .to_str()
        .filter(|value| {
            (1..=19).contains(&value.len()) && value.bytes().all(|byte| byte.is_ascii_digit())
        })
        .and_then(|value| value.parse().ok())
        .ok_or_else(|| {
            "STORAGE_UNVERIFIED: MSS_MIN_FREE_BYTES must be 1 to 19 decimal digits".into()
        })
}

#[cfg(windows)]
fn available_storage(root: &Path) -> io::Result<u64> {
    use std::{os::windows::ffi::OsStrExt, ptr};

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetDiskFreeSpaceExW(
            directory: *const u16,
            available_to_caller: *mut u64,
            total_capacity: *mut u64,
            total_free: *mut u64,
        ) -> i32;
    }

    let resolved = fs::canonicalize(root)?;
    let path: Vec<_> = resolved.as_os_str().encode_wide().chain([0]).collect();
    let mut available = 0;
    // The directory is a NUL-terminated UTF-16 string and the caller's output is a u64.
    let succeeded = unsafe {
        GetDiskFreeSpaceExW(
            path.as_ptr(),
            &mut available,
            ptr::null_mut(),
            ptr::null_mut(),
        )
    };
    if succeeded == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(available)
}

#[cfg(not(windows))]
fn available_storage(_root: &Path) -> io::Result<u64> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "Recording volume measurement requires Windows",
    ))
}

fn output_dir(root: &Path, prefix: &str) -> Result<PathBuf, String> {
    validate_path_shape(root)?;
    if let Err(error) = fs::symlink_metadata(root) {
        if error.kind() != io::ErrorKind::NotFound {
            return Err(format!("Read recording root: {error}"));
        }
        check_directory(root.parent().ok_or("Recording root has no parent")?)?;
        match private_dir(root) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(format!("Create recording root: {error}")),
        }
    }
    check_directory(root)?;
    for _ in 0..16 {
        let sequence = NEXT_DIRECTORY.fetch_add(1, Ordering::Relaxed);
        let path = root.join(format!(
            "{prefix}-{}-{}-{sequence}",
            utc_ms(),
            std::process::id()
        ));
        match private_dir(&path) {
            Ok(()) => return Ok(path),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(format!("Create recording directory: {error}")),
        }
    }
    Err("Could not allocate an unused recording directory".into())
}

fn new_file(path: &Path) -> Result<File, String> {
    new_file_with_open(path, |options, requested| options.open(requested))
}

fn new_file_with_open(
    path: &Path,
    open: impl FnOnce(&OpenOptions, &Path) -> io::Result<File>,
) -> Result<File, String> {
    let directory = path.parent().ok_or("Recording file has no directory")?;
    check_directory(directory)?;
    #[cfg(windows)]
    let expected = admitted_recording_file_path(directory, path)?;
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let file = open(&options, path).map_err(|error| format!("Create recording file: {error}"))?;
    let metadata = file
        .metadata()
        .map_err(|error| format!("Read created recording file: {error}"))?;
    if !metadata.is_file() || is_reparse(&metadata) {
        return Err("Created recording file is not a regular file".into());
    }
    #[cfg(windows)]
    if opened_artifact_path(&file)
        .map_err(|error| format!("Could not verify opened file path: {error}"))?
        != expected
    {
        return Err("Recording opened file path does not match the admitted file".into());
    }
    Ok(file)
}

fn write_new(path: &Path, data: &[u8]) -> Result<(), String> {
    write_contents(new_file(path)?, data)
}

fn write_contents(mut file: File, data: &[u8]) -> Result<(), String> {
    file.write_all(data)
        .and_then(|()| file.sync_data())
        .map_err(|error| format!("Write recording file: {error}"))
}

fn check_recording_file(metadata: &Metadata, limit: usize) -> Result<(), String> {
    if !metadata.is_file() || is_reparse(metadata) || metadata.len() > limit as u64 {
        return Err("Recording file is unsafe or exceeds its size limit".into());
    }
    Ok(())
}

#[cfg(windows)]
fn admitted_recording_file_path(directory: &Path, path: &Path) -> Result<PathBuf, String> {
    Ok(fs::canonicalize(directory)
        .map_err(|error| format!("Read recording directory: {error}"))?
        .join(path.file_name().ok_or("Recording file has no name")?))
}

fn read_owned_file(path: &Path, limit: usize) -> Result<Vec<u8>, String> {
    read_owned_file_with_open(path, limit, open_artifact)
}

fn read_owned_file_with_open(
    path: &Path,
    limit: usize,
    open: impl FnOnce(&Path) -> io::Result<File>,
) -> Result<Vec<u8>, String> {
    let directory = path.parent().ok_or("Recording file has no directory")?;
    check_directory(directory)?;
    let metadata =
        fs::symlink_metadata(path).map_err(|error| format!("Read recording file: {error}"))?;
    check_recording_file(&metadata, limit)?;
    #[cfg(windows)]
    let expected = admitted_recording_file_path(directory, path)?;
    let file = open(path).map_err(|error| format!("Read recording file: {error}"))?;
    let metadata = file
        .metadata()
        .map_err(|error| format!("Read opened recording file: {error}"))?;
    check_recording_file(&metadata, limit)?;
    #[cfg(windows)]
    if opened_artifact_path(&file)
        .map_err(|error| format!("Could not verify opened file path: {error}"))?
        != expected
    {
        return Err("Recording opened file path does not match the admitted file".into());
    }
    let mut bytes = Vec::new();
    file.take(limit as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| format!("Read recording file: {error}"))?;
    if bytes.len() > limit {
        return Err("Recording file exceeds its size limit".into());
    }
    Ok(bytes)
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;

    const APP_ID: &str = "app_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const PNG: &[u8] = &[
        0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13, 0x49, 0x48, 0x44, 0x52, 0, 0,
        0, 1, 0, 0, 0, 1, 8, 4, 0, 0, 0, 0xb5, 0x1c, 0x0c, 2, 0, 0, 0, 11, 0x49, 0x44, 0x41, 0x54,
        0x78, 0xda, 0x63, 0xfc, 0xff, 0x1f, 0, 3, 3, 2, 0, 0xef, 0x9a, 0x63, 0x6c, 0, 0, 0, 0,
        0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82,
    ];
    const PRIVATE: &str = "Private \u{041f}\u{0440}\u{0438}\u{0432}\u{0435}\u{0442}";

    pub(crate) struct Fixture(pub(crate) PathBuf);

    impl Fixture {
        pub(crate) fn new() -> Self {
            Self(output_dir(&std::env::temp_dir(), "mss-recording-test").unwrap())
        }

        pub(crate) fn recording(&self) -> Recording {
            Recording::start_with_space(
                &self.0,
                APP_ID,
                123,
                7,
                Evidence {
                    png: Some(PNG.into()),
                    tree: Some(
                        JsonValue::Object(fields([("value", PRIVATE.into())])).serialize_json(),
                    ),
                    errors: vec![],
                },
                0,
                |_| panic!("Disabled recording floor queried the volume"),
            )
            .unwrap()
        }
    }

    #[cfg(windows)]
    impl Fixture {
        pub(crate) fn recording_with_read_only_log(&self) -> Recording {
            let mut recording = self.recording();
            recording.log = Some(File::open(recording.directory.join(ACTIONS)).unwrap());
            recording
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.0).expect("remove owned recording test fixture");
        }
    }

    pub(crate) fn log(directory: &Path) -> Vec<JsonValue> {
        fs::read_to_string(directory.join(ACTIONS))
            .unwrap()
            .lines()
            .map(|line| JsonValue::deserialize_json_strict(line).unwrap())
            .collect()
    }

    fn record_text(recording: &mut Recording) {
        let input = JsonValue::Object(fields([("kind", "text".into()), ("text", PRIVATE.into())]));
        recording
            .action(input, "OUTCOME_UNKNOWN", Some(PRIVATE.into()))
            .unwrap();
    }

    #[test]
    fn failed_evidence_write_cannot_reuse_its_recording_budget() {
        for retained in [PNG.len(), PNG.len() / 2, 0] {
            let fixture = Fixture::new();
            let mut recording = fixture.recording();
            recording.evidence_bytes = MAX_EVIDENCE - PNG.len();
            let name = "failed-capture.png";
            let path = recording.directory.join(name);
            let failure = recording.save_file(name, PNG, MAX_PNG, |mut file, bytes| {
                assert_eq!(bytes, PNG);
                file.write_all(&bytes[..retained]).unwrap();
                file.sync_data().unwrap();
                Err("fixture evidence I/O failure".into())
            });
            assert_eq!(failure.unwrap_err(), "fixture evidence I/O failure");
            assert_eq!(fs::read(&path).unwrap(), &PNG[..retained]);
            assert!(recording.active);

            let refused = recording.screenshot(PNG);
            assert!(
                matches!(&refused, Err(error) if error.contains("Recording evidence exceeds its size limit")),
                "recording reused capacity after leaving {retained} bytes on disk: {refused:?}"
            );
            assert!(!recording.directory.join("screenshot-000001.png").exists());
            let [before] = recording.frames.as_slice() else {
                panic!("failed write must only preserve the original admitted frame");
            };
            assert_eq!(before.name, "screenshot-before.png");
            assert_eq!(before.len, PNG.len());
            assert_eq!(before.sha256, sha256_hash(PNG));
            assert_eq!(log(&recording.directory).len(), 1);
            assert_eq!(fs::read(&path).unwrap(), &PNG[..retained]);
            recording
                .finish(Evidence::default(), "operator stop")
                .unwrap();
        }
    }

    #[test]
    fn evidence_create_refusal_leaves_budget_available() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.evidence_bytes = MAX_EVIDENCE - PNG.len();
        let name = "existing-capture.png";
        let path = recording.directory.join(name);
        fs::write(&path, b"existing fixture").unwrap();

        let refused = recording.save_file(name, PNG, MAX_PNG, |_, _| {
            panic!("a failed create must not reach the writer");
        });
        assert!(matches!(refused, Err(error) if error.contains("Create recording file")));
        assert_eq!(fs::read(&path).unwrap(), b"existing fixture");
        let saved = recording.screenshot(PNG).unwrap();
        assert_eq!(fs::read(saved).unwrap(), PNG);
        assert_eq!(recording.evidence_bytes, MAX_EVIDENCE);
    }

    #[test]
    fn recording_appends_immediately_and_preserves_missing_after_evidence() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        assert!(recording.export("", ExportOptions::default()).is_err());
        record_text(&mut recording);
        let step = recording.screenshot(PNG).unwrap();
        assert!(step.is_file());
        let rows = log(&recording.directory);
        assert_eq!(rows.len(), 3);
        assert_eq!(
            rows[1].get("app_id").and_then(JsonValue::as_str),
            Some(APP_ID)
        );
        assert_eq!(rows[1].get("pid").and_then(JsonValue::as_u64), Some(123));
        assert_eq!(rows[1].get("window").and_then(JsonValue::as_u64), Some(7));
        assert_eq!(rows[1].get("sequence").and_then(JsonValue::as_u64), Some(2));
        assert_eq!(
            rows[1].get("observation").and_then(JsonValue::as_str),
            Some(PRIVATE)
        );
        assert!(
            rows[1]
                .get("utc_unix_ms")
                .and_then(JsonValue::as_u64)
                .unwrap()
                > 0
        );
        recording
            .finish(
                Evidence {
                    errors: vec!["capture missing".into()],
                    ..Evidence::default()
                },
                "REMOTE_UNAVAILABLE",
            )
            .unwrap();
        assert!(!recording.active);
        assert!(!recording.directory.join("screenshot-after.png").exists());
        assert!(!recording.directory.join("ui-after.json").exists());
        let rows = log(&recording.directory);
        assert_eq!(
            rows[3].get("reason").and_then(JsonValue::as_str),
            Some("REMOTE_UNAVAILABLE")
        );
        assert_eq!(
            rows[3].get("error_count").and_then(JsonValue::as_u64),
            Some(1)
        );
        assert!(recording.screenshot(PNG).is_err());
    }

    #[test]
    fn export_flags_default_private_and_can_be_selected_independently() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        record_text(&mut recording);
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let minimal = recording
            .export("Reviewed description", ExportOptions::default())
            .unwrap();
        let rows = log(&minimal);
        assert_eq!(
            rows[1].get("outcome").and_then(JsonValue::as_str),
            Some("OUTCOME_UNKNOWN")
        );
        assert!(rows[1].get("observation").is_none());
        assert!(rows[1].get("input").unwrap().get("text").is_none());
        assert!(!minimal.join("screenshot-before.png").exists());
        assert!(!minimal.join("ui-before.json").exists());
        let manifest = fs::read_to_string(minimal.join("manifest.json")).unwrap();
        assert!(manifest.contains("\"READY\""));
        assert_eq!(
            fs::read_to_string(minimal.join("description.md")).unwrap(),
            "Reviewed description"
        );
        let frames = recording
            .export(
                "",
                ExportOptions {
                    frames: true,
                    ..ExportOptions::default()
                },
            )
            .unwrap();
        assert_eq!(fs::read(frames.join("screenshot-before.png")).unwrap(), PNG);
        assert!(!frames.join("ui-before.json").exists());
        assert!(log(&frames)[1].get("observation").is_none());
        let tree = recording
            .export(
                "",
                ExportOptions {
                    tree: true,
                    ..ExportOptions::default()
                },
            )
            .unwrap();
        assert!(tree.join("ui-before.json").is_file());
        assert!(!tree.join("screenshot-before.png").exists());
        assert!(log(&tree)[1].get("observation").is_none());
        let text = recording
            .export(
                "",
                ExportOptions {
                    text: true,
                    ..ExportOptions::default()
                },
            )
            .unwrap();
        assert_eq!(
            log(&text)[1].get("observation").and_then(JsonValue::as_str),
            Some(PRIVATE)
        );
        assert!(!text.join("ui-before.json").exists());
        assert!(!text.join("screenshot-before.png").exists());
        assert_ne!(text, minimal);
    }

    #[cfg(windows)]
    #[test]
    fn standalone_screenshot_shares_the_root_quota_before_allocating() {
        const DATA: &str = "MSS_RECORDING_QUOTA_TEST_DATA";
        if std::env::var_os(DATA).is_none() {
            let fixture = Fixture::new();
            let root = fixture.0.join("proof/human-action-recording");
            fs::create_dir_all(&root).unwrap();
            let history = root.join("old.log");
            fs::write(&history, b"prior evidence").unwrap();
            fs::write(
                fixture.0.join("mss-storage-quota.json"),
                br#"{"max_bytes":1024}"#,
            )
            .unwrap();

            let code = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
            let mut command = std::process::Command::new(std::env::current_exe().unwrap());
            command
                .args([
                    "--exact",
                    "recording::tests::standalone_screenshot_shares_the_root_quota_before_allocating",
                ])
                .env(DATA, &fixture.0)
                .env("MSS_DATA_ROOT", &fixture.0)
                .env("MSS_RUNTIME_ROOT", code)
                .env_remove("MSS_MIN_FREE_BYTES");
            if let Some(python) = std::env::var_os("MSS_TEST_PYTHON") {
                command.env("MSS_DESKTOP_PYTHON", python);
            }
            let result = command.output().unwrap();
            assert!(
                result.status.success(),
                "shared recording quota fixture failed: {}{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            assert_eq!(fs::read(history).unwrap(), b"prior evidence");
            return;
        }

        let root =
            PathBuf::from(std::env::var_os(DATA).unwrap()).join("proof/human-action-recording");
        let held = StorageReservation::reserve(&root, 1024 - b"prior evidence".len() as u64)
            .unwrap()
            .expect("the configured quota must reserve a slot");
        let blocked = screenshot(&root, APP_ID, 123, 7, PNG);
        assert!(matches!(blocked, Err(error) if error.starts_with("STORAGE_QUOTA_EXHAUSTED")));
        assert_eq!(fs::read_dir(&root).unwrap().count(), 1);

        drop(held);
        let path = screenshot(&root, APP_ID, 123, 7, PNG).unwrap();
        assert_eq!(fs::read(&path).unwrap(), PNG);
        assert!(path.with_file_name(MANIFEST).is_file());
    }

    #[test]
    fn recording_start_refuses_insufficient_configured_headroom_before_allocating() {
        const CHILD: &str = "MSS_RECORDING_START_HEADROOM_TEST_CHILD";
        if std::env::var_os(CHILD).is_none() {
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "recording::tests::recording_start_refuses_insufficient_configured_headroom_before_allocating",
                ])
                .env(CHILD, "1")
                .env("MSS_MIN_FREE_BYTES", "9999999999999999999")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "recording start fixture failed: {}{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            return;
        }

        let fixture = Fixture::new();
        let start = Recording::start(
            &fixture.0,
            APP_ID,
            123,
            7,
            Evidence {
                png: Some(PNG.into()),
                ..Evidence::default()
            },
        );
        let expected = if cfg!(windows) {
            "STORAGE_PRESSURE"
        } else {
            "STORAGE_UNVERIFIED"
        };
        assert!(matches!(start, Err(error) if error.starts_with(expected)));
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 0);
    }

    #[test]
    fn recording_start_checks_payload_at_exact_headroom_and_keeps_prior_recording() {
        let fixture = Fixture::new();
        let floor = 1024;
        let tree = JsonValue::Object(fields([("value", PRIVATE.into())])).serialize_json();
        let payload = (PNG.len() + tree.len() + MAX_ENTRY) as u64;
        let evidence = || Evidence {
            png: Some(PNG.into()),
            tree: Some(tree.clone()),
            errors: vec![],
        };
        let mut first =
            Recording::start_with_space(&fixture.0, APP_ID, 123, 7, evidence(), floor, |path| {
                assert_eq!(path, fixture.0);
                Ok(floor + payload)
            })
            .unwrap();
        let log_path = first.directory.join(ACTIONS);
        let first_log = fs::read(&log_path).unwrap();
        let png_path = first.directory.join("screenshot-before.png");
        let tree_path = first.directory.join("ui-before.json");
        let assert_initial_files = || {
            assert_eq!(fs::read(&png_path).unwrap(), PNG);
            assert_eq!(fs::read(&tree_path).unwrap(), tree.as_bytes());
        };
        assert_initial_files();
        assert_eq!(first.sequence, 1);

        for (measured, expected) in [
            (Ok(floor + payload - 1), "STORAGE_PRESSURE"),
            (
                Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                "STORAGE_UNVERIFIED",
            ),
        ] {
            let second = Recording::start_with_space(
                &fixture.0,
                "app_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                246,
                8,
                evidence(),
                floor,
                |path| {
                    assert_eq!(path, fixture.0);
                    measured
                },
            );
            assert!(matches!(second, Err(error) if error.starts_with(expected)));
            assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
            assert_eq!(fs::read(&log_path).unwrap(), first_log);
            assert_initial_files();
            assert!(first.active);
        }
        first.finish(Evidence::default(), "STOPPED").unwrap();
        assert!(!first.active);
        assert!(fs::read(log_path).unwrap().starts_with(&first_log));
        assert_eq!(log(&first.directory).len(), 2);
        assert_initial_files();
    }

    #[test]
    fn recording_action_checks_exact_line_and_leaves_terminal_receipt_available() {
        let fixture = Fixture::new();
        let floor = 1024;
        for refusal in [None, Some("STORAGE_PRESSURE"), Some("STORAGE_UNVERIFIED")] {
            let mut recording = fixture.recording();
            let directory = recording.directory.clone();
            let path = directory.join(ACTIONS);
            let original = fs::read(&path).unwrap();
            let mut measured = None;
            let input =
                JsonValue::Object(fields([("kind", "text".into()), ("text", PRIVATE.into())]));
            let result =
                recording.action_with_space(input, "OUTCOME_UNKNOWN", None, |path, payload| {
                    assert_eq!(path, directory);
                    assert!(measured.replace(payload as usize).is_none());
                    check_storage_headroom(path, floor, payload, |_| match refusal {
                        Some("STORAGE_PRESSURE") => Ok(floor + payload - 1),
                        Some(_) => Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                        None => Ok(floor + payload),
                    })
                });

            let after_action = fs::read(&path).unwrap();
            if let Some(code) = refusal {
                assert!(matches!(&result, Err(error) if error.starts_with(code)));
                assert_eq!(after_action, original);
                assert_eq!(recording.missed_entries, 1);
            } else {
                result.unwrap();
                assert!(after_action.starts_with(&original));
                assert_eq!(Some(after_action.len() - original.len()), measured);
                assert_eq!(recording.missed_entries, 0);
                let rows = log(&directory);
                assert_eq!(
                    rows[1].get("outcome").and_then(JsonValue::as_str),
                    Some("OUTCOME_UNKNOWN")
                );
            }
            assert!(measured.is_some());
            assert!(recording.active);
            recording
                .finish_with_space(Evidence::default(), "STOPPED", |_, _| {
                    panic!("The terminal-only path must keep its existing storage behavior")
                })
                .unwrap();
            let finished = fs::read(&path).unwrap();
            assert!(finished.starts_with(&after_action));
            let rows = log(&directory);
            assert_eq!(rows.len(), if refusal.is_some() { 2 } else { 3 });
            let terminal = rows.last().unwrap();
            assert_eq!(
                terminal.get("event").and_then(JsonValue::as_str),
                Some("finish")
            );
            assert_eq!(
                terminal.get("sequence").and_then(JsonValue::as_u64),
                Some(3)
            );
            assert_eq!(
                terminal.get("missed_entries").and_then(JsonValue::as_u64),
                Some(u64::from(refusal.is_some()))
            );
        }
    }

    #[test]
    fn recording_finish_checks_optional_files_without_blocking_terminal_receipt() {
        let fixture = Fixture::new();
        let floor = 1024;
        let tree = JsonValue::Object(fields([("value", PRIVATE.into())])).serialize_json();
        let payload = (PNG.len() + tree.len() + MAX_ENTRY) as u64;
        for (measurement, refusal) in [
            (Ok(floor + payload), None),
            (Ok(floor + payload - 1), Some("STORAGE_PRESSURE")),
            (
                Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                Some("STORAGE_UNVERIFIED"),
            ),
        ] {
            let mut recording = fixture.recording();
            let original = fs::read(recording.directory.join(ACTIONS)).unwrap();
            let original_tree = fs::read(recording.directory.join("ui-before.json")).unwrap();
            let directory = recording.directory.clone();
            recording
                .finish_with_space(
                    Evidence {
                        png: Some(PNG.into()),
                        tree: Some(tree.clone()),
                        errors: Vec::new(),
                    },
                    "STOPPED",
                    |path, bytes| {
                        assert_eq!(path, directory);
                        assert_eq!(bytes, payload);
                        check_storage_headroom(path, floor, bytes, |_| measurement)
                    },
                )
                .unwrap();

            let rows = log(&directory);
            assert_eq!(rows.len(), 2);
            let terminal = &rows[1];
            assert_eq!(
                terminal.get("event").and_then(JsonValue::as_str),
                Some("finish")
            );
            assert_eq!(
                terminal.get("reason").and_then(JsonValue::as_str),
                Some("STOPPED")
            );
            assert!(recording.is_complete());
            assert!(!recording.active);
            assert!(
                fs::read(directory.join(ACTIONS))
                    .unwrap()
                    .starts_with(&original)
            );
            assert_eq!(
                fs::read(directory.join("ui-before.json")).unwrap(),
                original_tree
            );
            assert_eq!(
                fs::read(directory.join("screenshot-before.png")).unwrap(),
                PNG
            );
            if let Some(code) = refusal {
                assert!(!directory.join("ui-after.json").exists());
                assert!(!directory.join("screenshot-after.png").exists());
                let errors = terminal
                    .get("errors")
                    .and_then(JsonValue::as_array)
                    .unwrap();
                assert!(errors[0].as_str().unwrap().starts_with(code));
            } else {
                assert_eq!(
                    fs::read(directory.join("ui-after.json")).unwrap(),
                    tree.as_bytes()
                );
                assert_eq!(
                    fs::read(directory.join("screenshot-after.png")).unwrap(),
                    PNG
                );
                assert!(terminal.get("errors").is_none());
            }
        }
    }

    #[test]
    fn recording_finish_without_optional_files_does_not_query_space() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording
            .finish_with_space(Evidence::default(), "VIEWER_SHUTDOWN", |_, _| {
                panic!("journal-only finish must not query available space")
            })
            .unwrap();
        assert!(recording.is_complete());
        assert_eq!(log(&recording.directory).len(), 2);
    }

    #[test]
    fn recording_start_counts_only_eligible_artifacts_and_journals_rejected_ones() {
        let fixture = Fixture::new();
        let floor = 1024;
        let before = Evidence {
            png: Some(vec![0]),
            tree: Some(
                JsonValue::Object(fields([("value", "x".repeat(MAX_TREE).into())]))
                    .serialize_json(),
            ),
            errors: vec![],
        };
        let recording =
            Recording::start_with_space(&fixture.0, APP_ID, 123, 7, before, floor, |_| {
                Ok(floor + MAX_ENTRY as u64)
            })
            .unwrap();
        assert_eq!(fs::read_dir(&recording.directory).unwrap().count(), 1);
        let start = log(&recording.directory).pop().unwrap();
        assert_eq!(
            start.get("error_count").and_then(JsonValue::as_u64),
            Some(2)
        );
    }

    #[test]
    fn active_screenshot_payload_headroom_includes_journal_without_advancing_state() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        let directory = recording.directory.clone();
        let before = fs::read(directory.join(ACTIONS)).unwrap();
        let files = fs::read_dir(&directory).unwrap().count();
        let evidence_bytes = recording.evidence_bytes;
        let sequence = recording.sequence;
        let floor = 1024;
        for (measurement, code) in [
            (Ok(floor + PNG.len() as u64), "STORAGE_PRESSURE"),
            (
                Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                "STORAGE_UNVERIFIED",
            ),
        ] {
            let result = recording.screenshot_with_space(PNG, floor, |path| {
                assert_eq!(path, directory);
                measurement
            });
            assert!(
                matches!(&result, Err(error) if error.starts_with(code)),
                "{result:?}"
            );
            assert_eq!(fs::read(directory.join(ACTIONS)).unwrap(), before);
            assert_eq!(fs::read_dir(&directory).unwrap().count(), files);
            assert_eq!(
                (recording.sequence, recording.next_screenshot),
                (sequence, 1)
            );
            assert_eq!(recording.evidence_bytes, evidence_bytes);
            assert!(recording.active);
        }

        let path = recording
            .screenshot_with_space(PNG, floor, |_| Ok(floor + 4096))
            .unwrap();
        assert_eq!(path.file_name().unwrap(), "screenshot-000001.png");
        assert_eq!(fs::read(path).unwrap(), PNG);
        let after = fs::read(directory.join(ACTIONS)).unwrap();
        assert!(after.starts_with(&before));
        assert_eq!(recording.sequence, sequence + 1);
        assert_eq!(recording.evidence_bytes, evidence_bytes + PNG.len());
        assert_eq!(
            log(&directory)
                .last()
                .unwrap()
                .get("png")
                .and_then(JsonValue::as_str),
            Some("screenshot-000001.png")
        );
    }

    #[test]
    fn standalone_screenshot_payload_headroom_includes_manifest_before_allocation() {
        let fixture = Fixture::new();
        let root = &fixture.0;
        let floor = 1024;
        let sample = screenshot_with_space(root, APP_ID, 123, 7, PNG, 0, |_| {
            panic!("Disabled floor queried the capture volume")
        })
        .unwrap();
        let manifest = fs::read(sample.parent().unwrap().join(MANIFEST)).unwrap();
        let required = (PNG.len() + manifest.len()) as u64;
        for (measurement, code) in [
            (Ok(floor + required - 1), "STORAGE_PRESSURE"),
            (
                Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                "STORAGE_UNVERIFIED",
            ),
        ] {
            let result = screenshot_with_space(root, APP_ID, 123, 7, PNG, floor, |path| {
                assert_eq!(path, root);
                measurement
            });
            assert!(
                matches!(&result, Err(error) if error.starts_with(code)),
                "{result:?}"
            );
            assert_eq!(fs::read_dir(root).unwrap().count(), 1);
            assert_eq!(
                fs::read(sample.parent().unwrap().join(MANIFEST)).unwrap(),
                manifest
            );
        }
        let path =
            screenshot_with_space(root, APP_ID, 123, 7, PNG, floor, |_| Ok(floor + required))
                .unwrap();
        assert_eq!(fs::read(&path).unwrap(), PNG);
        let manifest = fs::read(path.parent().unwrap().join(MANIFEST)).unwrap();
        assert_eq!((PNG.len() + manifest.len()) as u64, required);
    }

    #[test]
    fn standalone_capture_and_identity_validation_do_not_reuse_paths() {
        let fixture = Fixture::new();
        assert!(screenshot(&fixture.0, "../escape", 123, 7, PNG).is_err());
        assert!(screenshot(&fixture.0, APP_ID, 123, 7, b"not a PNG").is_err());
        let a = screenshot(&fixture.0, APP_ID, 123, 7, PNG).unwrap();
        let b = screenshot(&fixture.0, APP_ID, 123, 7, PNG).unwrap();
        assert_ne!(a, b);
        assert_eq!(fs::read(a).unwrap(), PNG);
        assert_eq!(fs::read(b).unwrap(), PNG);
    }

    #[test]
    #[cfg(windows)]
    fn recording_read_requires_the_exact_opened_file_path() {
        let fixture = Fixture::new();
        let recording = fixture.recording();
        let path = recording.directory.join("ui-before.json");
        let bytes = fs::read(&path).unwrap();
        let same_parent = recording.directory.join("sibling.json");
        let other_directory = fixture.0.join("other");
        fs::create_dir(&other_directory).unwrap();
        let same_leaf = other_directory.join("ui-before.json");
        fs::write(&same_parent, &bytes).unwrap();
        fs::write(&same_leaf, &bytes).unwrap();

        for candidate in [&same_parent, &same_leaf] {
            let read = read_owned_file_with_open(&path, bytes.len(), |_| File::open(candidate));
            assert!(
                matches!(&read, Err(error) if error.contains("opened file path")),
                "accepted a handle to a different file with matching bytes: {read:?}"
            );
        }
        assert_eq!(read_owned_file(&path, bytes.len()).unwrap(), bytes);
        assert_eq!(fs::read(&same_parent).unwrap(), bytes);
        assert_eq!(fs::read(&same_leaf).unwrap(), bytes);
    }

    #[test]
    #[cfg(windows)]
    fn recording_write_requires_the_exact_created_file_path() {
        let fixture = Fixture::new();
        let path = fixture.0.join("recorded.json");
        let other_directory = fixture.0.join("other");
        fs::create_dir(&other_directory).unwrap();
        let same_parent = fixture.0.join("sibling.json");
        let same_leaf = other_directory.join("recorded.json");
        for candidate in [&same_parent, &same_leaf] {
            let write = new_file_with_open(&path, |options, requested| {
                assert_eq!(requested, path);
                options.open(candidate)
            })
            .and_then(|file| write_contents(file, b"synthetic evidence"));
            let bytes = fs::read(candidate).unwrap();
            assert!(
                matches!(&write, Err(error) if error.contains("opened file path")),
                "used a writer for a different file, result={write:?}, bytes={bytes:?}"
            );
            assert!(
                bytes.is_empty(),
                "the rejected file must contain no payload"
            );
            assert!(!path.exists(), "no file was created at the admitted path");
        }

        write_new(&path, b"owned evidence").unwrap();
        assert!(write_new(&path, b"replacement").is_err());
        assert_eq!(fs::read(&path).unwrap(), b"owned evidence");
    }

    #[cfg(windows)]
    #[test]
    fn export_rejects_configured_disk_headroom() {
        const CHILD: &str = "MSS_EXPORT_HEADROOM_TEST_CHILD";
        if std::env::var_os(CHILD).is_none() {
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "recording::tests::export_rejects_configured_disk_headroom",
                ])
                .env(CHILD, "1")
                .env("MSS_MIN_FREE_BYTES", "9999999999999999999")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "export fixture failed: {}{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            return;
        }

        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let original = fs::read(recording.directory.join(ACTIONS)).unwrap();
        let result = recording.export("prepared frame", ExportOptions::default());
        assert!(
            matches!(&result, Err(error) if error.starts_with("STORAGE_PRESSURE")),
            "configured disk headroom was not enforced: {result:?}"
        );
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
        assert_eq!(
            fs::read(recording.directory.join(ACTIONS)).unwrap(),
            original
        );
    }

    #[test]
    fn recording_headroom_allows_exact_floor_and_skips_disabled_measurement() {
        let fixture = Fixture::new();
        check_storage_headroom(&fixture.0, 0, 0, |_| {
            panic!("Disabled recording floor queried the volume")
        })
        .unwrap();

        let floor = 1024;
        let below = check_storage_headroom(&fixture.0, floor, 0, |path| {
            assert_eq!(path, fixture.0);
            Ok(floor - 1)
        });
        assert!(matches!(below, Err(error) if error.starts_with("STORAGE_PRESSURE")));
        check_storage_headroom(&fixture.0, floor, 0, |path| {
            assert_eq!(path, fixture.0);
            Ok(floor)
        })
        .unwrap();
    }

    #[test]
    fn export_counts_selected_files_and_manifest_before_allocating() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let options = ExportOptions {
            frames: true,
            tree: true,
            ..ExportOptions::default()
        };
        let description = "checked export";
        let original = fs::read(recording.directory.join(ACTIONS)).unwrap();
        let prepared = recording
            .export_with_space(description, options, 0, |_| {
                panic!("Disabled floor queried the export volume")
            })
            .unwrap();
        let manifest = fs::read(prepared.join(MANIFEST)).unwrap();
        let logical_size = |path: &Path| {
            fs::read_dir(path)
                .unwrap()
                .map(|entry| entry.unwrap().metadata().unwrap().len())
                .sum::<u64>()
        };
        let required = logical_size(&prepared);
        let floor = 1024;
        for (measurement, code) in [
            (Ok(floor + required - 1), "STORAGE_PRESSURE"),
            (
                Err(io::Error::from(io::ErrorKind::PermissionDenied)),
                "STORAGE_UNVERIFIED",
            ),
        ] {
            let refusal = recording.export_with_space(description, options, floor, |path| {
                assert_eq!(path, fixture.0);
                measurement
            });
            assert!(
                matches!(&refusal, Err(error) if error.starts_with(code)),
                "{refusal:?}"
            );
            assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 2);
            assert_eq!(fs::read(prepared.join(MANIFEST)).unwrap(), manifest);
            assert!(prepare_handoff(&prepared).is_ok());
            assert_eq!(
                fs::read(recording.directory.join(ACTIONS)).unwrap(),
                original
            );
        }

        let accepted = recording
            .export_with_space(description, options, floor, |path| {
                assert_eq!(path, fixture.0);
                Ok(floor + required)
            })
            .unwrap();
        assert_eq!(logical_size(&accepted), required);
        assert!(prepare_handoff(&accepted).is_ok());
        assert_eq!(
            fs::read(recording.directory.join(ACTIONS)).unwrap(),
            original
        );
    }

    #[test]
    fn export_space_floor_matches_router_decimal_contract() {
        use std::ffi::OsStr;

        assert_eq!(storage_floor(None), Ok(0));
        for (value, bytes) in [
            ("0", 0),
            ("0001", 1),
            ("9999999999999999999", 9_999_999_999_999_999_999),
        ] {
            assert_eq!(storage_floor(Some(OsStr::new(value))), Ok(bytes));
        }
        for value in ["", "+1", "-1", " 1", "1.0", "١", "00000000000000000000"] {
            assert!(storage_floor(Some(OsStr::new(value))).is_err(), "{value:?}");
        }
    }

    #[test]
    fn export_budget_is_shared_between_selected_frames_and_trees() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let tree_path = recording.directory.join("ui-before.json");
        let original = fs::read(&tree_path).unwrap();
        assert_eq!(recording.evidence_bytes, PNG.len() + original.len());
        let mut grown = original.clone();
        grown.push(b' ');
        fs::write(&tree_path, &grown).unwrap();
        let both = ExportOptions {
            frames: true,
            tree: true,
            ..ExportOptions::default()
        };

        let refused = recording.export("", both);
        assert!(
            matches!(&refused, Err(error) if error.contains("size limit")),
            "export admitted more bytes than were charged: {refused:?}"
        );
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
        assert_eq!(fs::read(&tree_path).unwrap(), grown);

        let frames_only = ExportOptions {
            tree: false,
            ..both
        };
        let directory = recording.export("", frames_only).unwrap();
        let frame_package = prepare_handoff(&directory).unwrap();
        assert_eq!(frame_package.files.len(), 1);
        assert_eq!(frame_package.files[0].bytes, PNG);

        fs::write(&tree_path, &original).unwrap();
        let directory = recording.export("", both).unwrap();
        let full_package = prepare_handoff(&directory).unwrap();
        assert_eq!(full_package.files.len(), 2);
        assert_eq!(
            full_package
                .files
                .iter()
                .map(|file| file.bytes.len())
                .sum::<usize>(),
            recording.evidence_bytes
        );
    }

    #[test]
    fn export_rejects_altered_recording_png_prefix() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let path = recording.directory.join("screenshot-before.png");
        let truncated = &PNG[..24];
        fs::write(&path, truncated).unwrap();
        let options = ExportOptions {
            frames: true,
            ..ExportOptions::default()
        };

        let result = recording.export("", options);
        assert!(
            matches!(&result, Err(error) if error.contains("Recording evidence changed")),
            "{result:?}"
        );
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
        assert_eq!(fs::read(&path).unwrap(), truncated);

        fs::write(&path, PNG).unwrap();
        let directory = recording.export("", options).unwrap();
        let package = prepare_handoff(&directory).unwrap();
        assert_eq!(package.files.len(), 1);
        assert_eq!(package.files[0].bytes, PNG);
    }

    #[test]
    fn export_rejects_altered_recording_tree_at_same_length() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let path = recording.directory.join("ui-before.json");
        let original = fs::read_to_string(&path).unwrap();
        let altered = original.replacen("Private ", "Changed ", 1);
        assert_ne!(altered, original);
        assert_eq!(altered.len(), original.len());
        assert!(JsonValue::deserialize_json_strict(&altered).is_ok());
        fs::write(&path, &altered).unwrap();
        let options = ExportOptions {
            tree: true,
            ..ExportOptions::default()
        };

        let result = recording.export("", options);
        assert!(
            matches!(&result, Err(error) if error.contains("Recording evidence changed")),
            "{result:?}"
        );
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
        assert_eq!(fs::read_to_string(&path).unwrap(), altered);
    }

    #[test]
    fn screenshot_log_limit_refuses_png_before_creating_evidence() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        let log_path = recording.directory.join(ACTIONS);
        let before = fs::read(&log_path).unwrap();
        let initial_evidence = recording.evidence_bytes;
        let initial_sequence = recording.sequence;
        let initial_number = recording.next_screenshot;
        recording.log_bytes = MAX_LOG - MAX_ENTRY;

        let refused = recording.screenshot_with_space(PNG, 0, |_| {
            panic!("Disabled storage floor must not query the volume")
        });
        assert!(matches!(refused, Err(error) if error.contains("log exceeds")));
        assert!(!recording.directory.join("screenshot-000001.png").exists());
        assert_eq!(recording.evidence_bytes, initial_evidence);
        assert_eq!(recording.next_screenshot, initial_number);
        assert_eq!(recording.frames.len(), 1);
        assert_eq!(recording.sequence, initial_sequence + 1);
        assert_eq!(recording.missed_entries, 1);
        assert_eq!(fs::read(&log_path).unwrap(), before);
        assert!(recording.active);

        recording.finish(Evidence::default(), "STOPPED").unwrap();
        // Restore the actual byte count for export after checking the terminal reserve.
        recording.log_bytes = fs::metadata(&log_path).unwrap().len() as usize;
        let directory = recording
            .export(
                "",
                ExportOptions {
                    frames: true,
                    ..ExportOptions::default()
                },
            )
            .unwrap();
        let package = prepare_handoff(&directory).unwrap();
        assert_eq!(package.files.len(), 1);
        let rows = log(&recording.directory);
        assert_eq!(
            rows.last()
                .unwrap()
                .get("missed_entries")
                .and_then(JsonValue::as_u64),
            Some(1)
        );
    }

    #[test]
    fn export_refuses_same_length_edit_of_the_original_action_log() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        record_text(&mut recording);
        recording.finish(Evidence::default(), "STOPPED").unwrap();

        let path = recording.directory.join(ACTIONS);
        let original = fs::read_to_string(&path).unwrap();
        let altered = original.replacen("OUTCOME_UNKNOWN", "FIXTURE_CHANGED", 1);
        assert_ne!(altered, original);
        assert_eq!(altered.len(), original.len());
        assert!(
            altered
                .lines()
                .all(|line| JsonValue::deserialize_json_strict(line).is_ok())
        );
        fs::write(&path, &altered).unwrap();

        let refused = recording.export("", ExportOptions::default());
        assert!(
            matches!(&refused, Err(error) if error.contains("Recording action log changed")),
            "{refused:?}"
        );
        assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 1);
        assert_eq!(fs::read_to_string(&path).unwrap(), altered);

        fs::write(&path, &original).unwrap();
        let directory = recording.export("", ExportOptions::default()).unwrap();
        let package = prepare_handoff(&directory).unwrap();
        assert!(package.actions.contains("OUTCOME_UNKNOWN"));
        assert!(!package.actions.contains(PRIVATE));
    }

    #[test]
    fn export_budget_refuses_a_file_larger_than_its_manifest_entry() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let options = ExportOptions {
            frames: true,
            ..ExportOptions::default()
        };
        let directory = recording.export("", options).unwrap();
        assert!(prepare_handoff(&directory).is_ok());
        let path = directory.join("screenshot-before.png");
        let mut grown = PNG.to_vec();
        grown.push(0);
        fs::write(&path, &grown).unwrap();

        let error = prepare_handoff(&directory).err().unwrap();
        assert!(error.contains("size limit"), "{error}");
        assert_eq!(fs::read(&path).unwrap(), grown);

        let mut replaced = PNG.to_vec();
        *replaced.last_mut().unwrap() ^= 1;
        fs::write(&path, &replaced).unwrap();
        let error = prepare_handoff(&directory).err().unwrap();
        assert!(error.contains("Recording export file changed"), "{error}");
    }

    #[test]
    fn handoff_reads_verified_export_only_and_freezes_selected_bytes() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        record_text(&mut recording);
        recording.screenshot(PNG).unwrap();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        assert!(prepare_handoff(&recording.directory).is_err());
        let directory = recording
            .export(
                "Explicitly reviewed",
                ExportOptions {
                    text: true,
                    frames: true,
                    tree: true,
                },
            )
            .unwrap();
        let package = prepare_handoff(&directory).unwrap();
        assert_eq!(package.directory, directory);
        assert!(package.manifest.contains("\"READY\""));
        assert_eq!(package.description, "Explicitly reviewed");
        assert!(package.actions.contains(PRIVATE));
        assert_eq!(
            package
                .files
                .iter()
                .map(|file| file.name.as_str())
                .collect::<Vec<_>>(),
            [
                "screenshot-000001.png",
                "screenshot-before.png",
                "ui-before.json"
            ]
        );
        fs::write(directory.join("screenshot-before.png"), b"changed").unwrap();
        assert!(prepare_handoff(&directory).is_err());
        assert_eq!(package.files[1].bytes, PNG);
    }

    #[test]
    fn handoff_rejects_missing_and_unapproved_export_files() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let chosen = recording
            .export(
                "",
                ExportOptions {
                    tree: true,
                    ..ExportOptions::default()
                },
            )
            .unwrap();
        fs::remove_file(chosen.join("ui-before.json")).unwrap();
        assert!(prepare_handoff(&chosen).is_err());
        let minimal = recording.export("", ExportOptions::default()).unwrap();
        fs::write(minimal.join("ui-before.json"), b"unexpected").unwrap();
        assert!(prepare_handoff(&minimal).is_err());
    }

    #[test]
    fn failed_closed_recording_keeps_its_distinct_reason_in_the_reviewed_package() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording
            .finish(Evidence::default(), "APP_FAILED_CLOSED")
            .unwrap();
        let directory = recording.export("", ExportOptions::default()).unwrap();
        let package = prepare_handoff(&directory).unwrap();
        let entries = log(&directory);
        assert_eq!(
            entries
                .last()
                .unwrap()
                .get("reason")
                .and_then(JsonValue::as_str),
            Some("APP_FAILED_CLOSED")
        );
        assert!(package.actions.contains("APP_FAILED_CLOSED"));
    }

    #[test]
    fn handoff_rejects_disallowed_text_even_with_matching_inventory_digest() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        record_text(&mut recording);
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let directory = recording.export("", ExportOptions::default()).unwrap();
        let package = prepare_handoff(&directory).unwrap();
        assert!(!package.actions.contains(PRIVATE));
        assert!(package.files.is_empty());
        let mut entries = log(&directory);
        entries[1]
            .as_object_mut()
            .unwrap()
            .insert("observation".into(), PRIVATE.into());
        let changed = entries
            .iter()
            .flat_map(|entry| json_line(entry).unwrap())
            .collect::<Vec<_>>();
        fs::write(directory.join(ACTIONS), &changed).unwrap();
        let mut manifest = JsonValue::deserialize_json_strict(&package.manifest).unwrap();
        let files = manifest
            .as_object_mut()
            .unwrap()
            .get_mut("files")
            .unwrap()
            .as_array_mut()
            .unwrap();
        let action = files
            .iter_mut()
            .find(|file| file.get("name").and_then(JsonValue::as_str) == Some(ACTIONS))
            .unwrap();
        let fields = action.as_object_mut().unwrap();
        fields.insert("sha256".into(), digest(&changed).into());
        fields.insert("bytes".into(), (changed.len() as u64).into());
        fs::write(directory.join(MANIFEST), json_line(&manifest).unwrap()).unwrap();
        assert!(prepare_handoff(&directory).is_err());
    }

    #[test]
    fn handoff_rejects_duplicate_manifest_keys_with_hidden_text() {
        let fixture = Fixture::new();
        let mut recording = fixture.recording();
        recording.finish(Evidence::default(), "STOPPED").unwrap();
        let directory = recording.export("", ExportOptions::default()).unwrap();
        let package = prepare_handoff(&directory).unwrap();
        let hidden = format!(
            "{{\"status\":{},{}",
            PRIVATE.serialize_json(),
            &package.manifest[1..]
        );
        fs::write(directory.join(MANIFEST), hidden).unwrap();
        assert!(prepare_handoff(&directory).is_err());
    }
}
