//! Desktop client of the existing local MSS MCP stdio server.
use crate::artifact_path::open_artifact;
#[cfg(windows)]
use crate::artifact_path::opened_artifact_path;
use crate::explorer_dialog::{DocumentTarget, ExplorerDialog, ExplorerFolder, SaveSelection};
use crate::human_input::Input;
use crate::recording::{self, Evidence, ExportOptions, HandoffPackage, Recording};
use makepad_widgets::makepad_draw::image_cache::ImageBuffer;
use makepad_widgets::makepad_platform::makepad_micro_serde::{DeJson, JsonValue, SerJson};
use makepad_widgets::makepad_platform::makepad_network::digest::{Sha256, sha256_hash};
use makepad_widgets::{DVec2, KeyModifiers, SignalToUI};
use std::{
    collections::HashMap,
    fs,
    io::{self, BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio as StdioConfig},
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, RecvTimeoutError, SyncSender, TryRecvError, TrySendError},
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const MAX_REPLY_BYTES: u64 = 1024 * 1024;
const MAX_PNG_BYTES: u64 = 16 * 1024 * 1024;
const MAX_INLINE_GRAB_REPLY_BYTES: u64 = MAX_REPLY_BYTES + MAX_PNG_BYTES.div_ceil(3) * 4;
const RETAINED_GRAB_METADATA_CAPABILITY: &str = "mss.retained_grab_metadata_only";
const FRAME_SEQUENCE_CAPABILITY: &str = "mss.frame_sequence";
const MAX_PNG_CHUNKS: u32 = 4_096;
const MAX_PNG_TEXT_CHUNKS: u32 = 64;
const MAX_PNG_TEXT_BYTES: u64 = 64 * 1024;
const MAX_FRAME_PIXELS: u64 = 16 * 1024 * 1024;
const MAX_FRAME_AXIS: u32 = 16_384;
const POLL_INTERVAL: Duration = Duration::from_millis(25);
const ROUTER_CLOSE_TIMEOUT: Duration = Duration::from_secs(90);

#[derive(Clone, PartialEq, Eq)]
pub struct Session {
    pub id: String,
    window: u64,
    pub pid: u64,
    birth: Option<String>,
    pub owner: bool,
    pub resize_allowed: bool,
    pub input_allowed: bool,
    artifacts: PathBuf,
}

#[cfg(test)]
pub(super) fn owned_session_fixture() -> Session {
    Session {
        id: "app_00000000000000000000000000000001".into(),
        window: 7,
        pid: 42,
        birth: Some("2026-11-07T07:02:42.3335099Z".into()),
        owner: true,
        resize_allowed: true,
        input_allowed: true,
        artifacts: PathBuf::new(),
    }
}

#[derive(Clone, Copy, PartialEq)]
pub struct ResizeGeometry {
    pub requested: [u32; 2],
    pub layout: [f64; 2],
    pub dpi: f64,
}

#[derive(Clone, Copy, PartialEq)]
pub struct InputGeometry {
    pub resize: ResizeGeometry,
    pub pixels: [u32; 2],
}

impl InputGeometry {
    fn matches(self, window: &JsonValue) -> bool {
        pair(window, "sz", JsonValue::as_f64) == Some(self.resize.layout)
            && pair(window, "px", |value| u32::try_from(value.as_u64()?).ok()) == Some(self.pixels)
            && window.get("dpi").and_then(JsonValue::as_f64) == Some(self.resize.dpi)
    }
}

enum MutationStatusError {
    ProcessChanged,
    PriorOutcomeUnknown,
}

impl MutationStatusError {
    fn message(self) -> &'static str {
        match self {
            Self::ProcessChanged => "MSS · WINDOW_UNVERIFIED · selected process identity changed",
            Self::PriorOutcomeUnknown => {
                "MSS · OUTCOME_UNKNOWN · Selected app has an unresolved prior operation"
            }
        }
    }
}

fn check_mutation_status(status: &JsonValue, expected_pid: u64) -> Result<(), MutationStatusError> {
    if status.get("pid").and_then(JsonValue::as_u64) != Some(expected_pid) {
        return Err(MutationStatusError::ProcessChanged);
    }
    if status.get("state").and_then(JsonValue::as_str) == Some("OUTCOME_UNKNOWN") {
        return Err(MutationStatusError::PriorOutcomeUnknown);
    }
    Ok(())
}

fn human_view_allowed(app: &JsonValue, owner: bool, capability: &str) -> bool {
    (owner || app.get("mode").and_then(JsonValue::as_str) == Some("control"))
        && app.get(capability) == Some(&JsonValue::Bool(true))
}

fn implicit_window(status: &JsonValue) -> Result<u64, String> {
    let windows = status.get("w").and_then(JsonValue::as_array);
    let Some([window]) = windows.map(Vec::as_slice) else {
        return Err(
            "MSS · WINDOW_UNVERIFIED · Desktop requires exactly one live window at connect".into(),
        );
    };
    let id = window
        .get("i")
        .and_then(JsonValue::as_u64)
        .ok_or("MSS · WINDOW_UNVERIFIED · live window has no numeric identity")?;
    bound_window(status, id)?;
    Ok(id)
}

fn window_rows_by_id(rows: &JsonValue) -> Option<HashMap<u64, &JsonValue>> {
    let mut by_id = HashMap::new();
    for row in rows.as_array()? {
        let id = row.get("i")?.as_u64()?;
        if by_id.insert(id, row).is_some() {
            return None;
        }
    }
    Some(by_id)
}

fn bound_window(status: &JsonValue, id: u64) -> Result<&JsonValue, String> {
    if let Some(closed) = status.get("closed") {
        let closed = window_rows_by_id(closed)
            .ok_or("MSS · WINDOW_UNVERIFIED · invalid closed window history")?;
        if closed.contains_key(&id) {
            return Err("MSS · WINDOW_UNVERIFIED · selected slot was reported closed".into());
        }
    }
    let windows = status
        .get("w")
        .and_then(window_rows_by_id)
        .ok_or("MSS · WINDOW_UNVERIFIED · invalid or missing live windows")?;
    windows
        .get(&id)
        .copied()
        .ok_or_else(|| "MSS · WINDOW_UNVERIFIED · selected live window missing".into())
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum FrameSequence {
    Legacy,
    Unverified,
    Observed(u64),
}

impl FrameSequence {
    fn from_reply(supported: bool, value: Option<&JsonValue>, minimum: u64) -> Self {
        if !supported {
            return Self::Legacy;
        }
        value
            .and_then(JsonValue::as_u64)
            .filter(|&value| (minimum..=i64::MAX as u64).contains(&value))
            .map_or(Self::Unverified, Self::Observed)
    }

    pub fn allows_pointer(self) -> bool {
        self != Self::Unverified
    }

    fn argument(self, supported: bool) -> Result<String, String> {
        match (self, supported) {
            (Self::Legacy, false) => Ok(String::new()),
            (Self::Observed(sequence), true) => Ok(format!(r#","if_frame_sequence":{sequence}"#)),
            _ => Err("MSS · FRAME_UNVERIFIED".into()),
        }
    }
}

pub struct Frame {
    pub sequence: FrameSequence,
    pub resize: Option<ResizeGeometry>,
    pub pixels: [u32; 2],
    pub sha256: String,
}

pub enum RecordingCommand {
    Start,
    Stop,
    Screenshot,
    Export {
        directory: PathBuf,
        description: String,
        options: ExportOptions,
    },
}

pub struct RecordingStatus {
    pub active: bool,
    pub message: String,
    pub directory: Option<PathBuf>,
    pub recording_directory: Option<PathBuf>,
}

pub struct RecordingFailure {
    pub message: String,
    pub active: Option<bool>,
}

impl RecordingFailure {
    fn after_request(
        message: String,
        session: Option<&Session>,
        recording: Option<&(String, Recording)>,
    ) -> Self {
        let active = recording
            .filter(|(app_id, _)| session.is_some_and(|session| &session.id == app_id))
            .map(|(_, recording)| recording.active);
        Self { message, active }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PendingOwnedLaunch {
    pub id: String,
    pub profile: &'static str,
    pid: Option<u64>,
    birth: Option<String>,
}

impl PendingOwnedLaunch {
    fn matching_id<'a>(profile: &str, value: &'a JsonValue) -> Option<&'a str> {
        let id = value.get("app_id")?.as_str()?;
        (valid_app_id(id)
            && !id.bytes().any(|byte| byte.is_ascii_uppercase())
            && value.get("profile").and_then(JsonValue::as_str) == Some(profile)
            && value
                .get("owner")
                .is_none_or(|owner| owner == &JsonValue::Bool(true)))
        .then_some(id)
    }

    pub(super) fn from_ready(profile: &'static str, value: &JsonValue) -> Option<Self> {
        let id = Self::matching_id(profile, value)?;
        if value.get("state").and_then(JsonValue::as_str) != Some("READY")
            || value
                .get("startup_failed")
                .is_some_and(|failed| failed != &JsonValue::Bool(false))
        {
            return None;
        }
        let pid = value.get("pid")?.as_u64().filter(|&pid| pid > 0)?;
        let birth = app_birth_utc(value)?;
        Some(Self {
            id: id.into(),
            profile,
            pid: Some(pid),
            birth: Some(birth.into()),
        })
    }

    pub(super) fn from_refusal(profile: &'static str, value: &JsonValue) -> Option<Self> {
        let id = Self::matching_id(profile, value)?;
        if value.get("startup_failed") != Some(&JsonValue::Bool(true)) {
            return None;
        }
        let state = value.get("state").and_then(JsonValue::as_str);
        let publication = value.get("cleanup_publication");
        let unpublished = publication.and_then(JsonValue::as_str) == Some("NOT_VERIFIED");
        if !(state == Some("CLEANUP_PENDING") && (publication.is_none() || unpublished)
            || state == Some("FAILED_CLOSED") && unpublished)
        {
            return None;
        }
        let pid = match value.get("pid") {
            None | Some(JsonValue::Null) => None,
            Some(field) => Some(field.as_u64().filter(|&pid| pid > 0)?),
        };
        let birth = match value.get("app_birth_utc") {
            None | Some(JsonValue::Null) => None,
            Some(_) => Some(app_birth_utc(value)?.to_owned()),
        };
        Some(Self {
            id: id.into(),
            profile,
            pid,
            birth,
        })
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct SavedFile {
    pub filename: String,
    pub size_bytes: u64,
}

pub struct SaveFolder {
    pub app_id: String,
    pub profile: String,
    pub state: String,
}

pub enum Job {
    Launch(&'static str),
    Attach {
        id: String,
        profile: Option<&'static str>,
    },
    Discover(Option<&'static str>),
    PrepareExplorer(Option<Session>),
    SaveFromExplorer(SaveSelection),
    Detach(Session),
    RecoverAttachment(String),
    Resize {
        session: Session,
        size: [u32; 2],
    },
    Preview {
        session: Session,
        previous_sha256: Option<String>,
        previous_resize: Option<(ResizeGeometry, [u32; 2])>,
    },
    Input {
        session: Session,
        geometry: InputGeometry,
        frame_sequence: FrameSequence,
        event: Input,
    },
    Recording {
        session: Option<Session>,
        command: RecordingCommand,
    },
    Close(Session),
    RecheckOwnedClose(Session),
    RecheckOwnedLaunch(PendingOwnedLaunch),
}

impl Job {
    pub fn requires_existing_connection(&self) -> bool {
        matches!(
            self,
            Self::Preview { .. }
                | Self::RecoverAttachment(_)
                | Self::PrepareExplorer(Some(_))
                | Self::SaveFromExplorer(_)
        ) || self.is_owner_cleanup_recheck()
    }

    pub fn is_explorer(&self) -> bool {
        matches!(self, Self::PrepareExplorer(_) | Self::SaveFromExplorer(_))
    }

    pub fn is_owner_cleanup_recheck(&self) -> bool {
        matches!(
            self,
            Self::RecheckOwnedClose(_) | Self::RecheckOwnedLaunch(_)
        )
    }
}

pub enum Reply {
    Connected(Session),
    OwnedLaunchCleanupPending(PendingOwnedLaunch),
    OwnedLaunchCleanupUnverified {
        launch: PendingOwnedLaunch,
        error: String,
    },
    OwnedLaunchCleanupSettled {
        launch: PendingOwnedLaunch,
        error: Option<String>,
    },
    AttachmentCleanupPending {
        id: String,
        recording: Option<RecordingStatus>,
    },
    AttachmentReleased(String),
    AttachmentUnverified {
        id: String,
        error: String,
        recording: Option<RecordingStatus>,
    },
    Discovered(Vec<(String, u64)>),
    ExplorerReady(Result<ExplorerDialog, String>),
    ExplorerSaved(Result<String, String>),
    Frame(Frame, ImageBuffer),
    PreviewUnchanged {
        sha256: String,
        sequence: FrameSequence,
    },
    PreviewMappingChanged {
        session: Session,
        requested: [u32; 2],
    },
    PreviewDowngraded {
        frame: Option<(Frame, ImageBuffer)>,
        resize_allowed: bool,
        verified_resize: bool,
        recording: Option<RecordingStatus>,
    },
    PreviewUnavailable {
        code: &'static str,
        previous_resize: Option<(ResizeGeometry, [u32; 2])>,
        recording: Option<RecordingStatus>,
    },
    ResizeStorageRefused {
        session: Session,
        requested: [u32; 2],
        code: &'static str,
    },
    ResizeReadbackUnavailable {
        session: Session,
        error: String,
        recording: Option<RecordingStatus>,
    },
    Input {
        result: Result<(), String>,
        recording: Option<RecordingStatus>,
    },
    InputControlLost {
        session: Session,
        error: String,
        recording: Option<RecordingStatus>,
    },
    Recording(Result<RecordingStatus, RecordingFailure>),
    Prepared {
        status: RecordingStatus,
        package: HandoffPackage,
    },
    Disconnected {
        recording: Option<RecordingStatus>,
        error: Option<String>,
    },
    OwnedCloseUnconfirmed {
        error: String,
        recording: Option<RecordingStatus>,
    },
    OwnedCloseCheckUnverified(String),
    SessionError {
        error: String,
        recording: Option<RecordingStatus>,
    },
}

#[derive(Debug, PartialEq, Eq)]
enum DisconnectOutcome {
    Detached,
    Closed,
    FailedClosed,
}

const FAILED_CLOSED_NOTICE: &str =
    "MSS · FAILED_CLOSED · App exit confirmed after a lifecycle failure";

pub(super) const STALE_PREVIEW_MAPPING: &str = "MSS · STALE_GEOMETRY · preview mapping changed";

pub(super) const STALE_INPUT_FRAME: &str = "MSS · STALE_FRAME";
pub(super) const STALE_INPUT_GEOMETRY: &str = "MSS · STALE_GEOMETRY · Input projection changed";

enum ToolCallError {
    Refused(String),
    LaunchCleanupPending(JsonValue),
    ControlLost(String),
    ResizeStorageRefused(&'static str),
    Other(String),
}

fn resize_control_lost(value: &JsonValue) -> bool {
    let text = |key| value.get(key).and_then(JsonValue::as_str);
    let state = text("operation_state");
    let effect = text("effect");
    match text("code") {
        Some("CONTROL_REQUIRED") => {
            (value.get("operation_state").is_none() && value.get("effect").is_none())
                || (state == Some("FAILED") && effect == Some("NOT_APPLIED"))
        }
        Some("CANCELLED") => {
            state == Some("CANCELLED")
                && effect == Some("NOT_DISPATCHED")
                && text("operation_code") == Some("CONTROL_REVOKED")
        }
        _ => false,
    }
}

fn raw_input_control_lost(value: &JsonValue) -> bool {
    if value.get("native_ack").is_some() || value.get("app_id").is_some() {
        return false;
    }
    let text = |key| value.get(key).and_then(JsonValue::as_str);
    match text("code") {
        Some("CONTROL_REQUIRED") => {
            [
                "operation_id",
                "operation_sequence",
                "operation_code",
                "operation_state",
                "effect",
            ]
            .iter()
            .all(|key| value.get(key).is_none())
                || confirmed_failed_operation(value, "CONTROL_REQUIRED", "NOT_VERIFIED")
        }
        Some("CANCELLED") => {
            text("operation_state") == Some("CANCELLED")
                && text("effect") == Some("NOT_DISPATCHED")
                && text("operation_code") == Some("CONTROL_REVOKED")
                && confirmed_operation_identity(value)
        }
        _ => false,
    }
}

fn confirmed_failed_operation(value: &JsonValue, code: &str, effect: &str) -> bool {
    let text = |key| value.get(key).and_then(JsonValue::as_str);
    text("operation_state") == Some("FAILED")
        && text("effect") == Some(effect)
        && value
            .get("operation_code")
            .is_none_or(|field| field.as_str() == Some(code))
        && confirmed_operation_identity(value)
}

fn confirmed_operation_identity(value: &JsonValue) -> bool {
    value
        .get("operation_id")
        .and_then(JsonValue::as_str)
        .and_then(|id| id.strip_prefix("op_"))
        .is_some_and(|id| {
            id.len() == 32
                && id
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        })
        && value
            .get("operation_sequence")
            .and_then(JsonValue::as_i64)
            .is_some_and(|sequence| sequence > 0)
}

impl From<String> for ToolCallError {
    fn from(message: String) -> Self {
        Self::Other(message)
    }
}

impl ToolCallError {
    fn unverified_scoped_result(reason: &str) -> Self {
        Self::Other(format!("MSS · OUTCOME_UNKNOWN · {reason}"))
    }

    fn message(self) -> String {
        match self {
            Self::Refused(code) | Self::ControlLost(code) => format!("MSS · {code}"),
            Self::ResizeStorageRefused(code) => format!("MSS · {code}"),
            Self::LaunchCleanupPending(_) => "MSS · CLEANUP_PENDING".into(),
            Self::Other(message) => message,
        }
    }
}

pub(super) fn is_outcome_unknown(error: &str) -> bool {
    error
        .strip_prefix("MSS · OUTCOME_UNKNOWN")
        .is_some_and(|detail| detail.is_empty() || detail.starts_with(" · "))
}

pub struct Completion {
    pub slot: usize,
    pub result: Result<Reply, String>,
    pub failure: Option<String>,
}

pub(super) fn report_shutdown_error(message: std::fmt::Arguments<'_>) {
    static DIAGNOSTICS: OnceLock<Option<SyncSender<String>>> = OnceLock::new();
    let messages = DIAGNOSTICS.get_or_init(|| {
        let (send, receive) = mpsc::sync_channel::<String>(8);
        let _writer = thread::Builder::new()
            .name("mss-shutdown-diagnostics".into())
            .spawn(move || {
                for message in receive {
                    let _ = writeln!(io::stderr().lock(), "{message}");
                }
            })
            .ok()?;
        Some(send)
    });
    if let Some(messages) = messages {
        // Cleanup and Quit cannot wait for the diagnostic writer to drain.
        let _ = messages.try_send(message.to_string());
    }
}

fn before_peer_error(job: &Job, error: String) -> Result<Reply, String> {
    if matches!(job, Job::PrepareExplorer(_)) {
        Ok(Reply::ExplorerReady(Err(error)))
    } else if matches!(job, Job::SaveFromExplorer(_)) {
        Ok(Reply::ExplorerSaved(Err(error)))
    } else if matches!(job, Job::Recording { .. }) {
        Ok(Reply::Recording(Err(RecordingFailure {
            message: format!("MSS · NOT_DISPATCHED · {error}"),
            active: None,
        })))
    } else {
        Err(error)
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum WorkerSubmitError {
    Busy,
    Closed,
}

pub struct Worker {
    jobs: Option<SyncSender<(usize, Job)>>,
    completions: Receiver<Completion>,
    stopping: Arc<AtomicBool>,
    thread: JoinHandle<Result<(), String>>,
}

impl Worker {
    pub fn start() -> io::Result<Self> {
        let (jobs, requests) = mpsc::sync_channel(1);
        let (results, completions) = mpsc::channel();
        let stopping = Arc::new(AtomicBool::new(false));
        let cancelled = Arc::clone(&stopping);
        let thread = thread::Builder::new().spawn(move || {
            let mut peer: Option<Peer> = None;
            let mut connection_lost = false;
            let mut shutdown_error = None;
            while let Ok((slot, job)) = requests.recv() {
                if cancelled.load(Ordering::Acquire) {
                    break;
                }
                let result = match peer.as_mut() {
                    Some(peer) => peer.perform(slot, job),
                    None if connection_lost => {
                        before_peer_error(&job, "MSS · TRANSPORT_LOST · reopen Desktop".into())
                    }
                    None if matches!(job, Job::Preview { .. }) => before_peer_error(
                        &job,
                        "MSS · TRANSPORT_LOST · Original connection is unavailable".into(),
                    ),
                    None if job.requires_existing_connection() => before_peer_error(
                        &job,
                        "MSS · CLEANUP_PENDING · Original connection is unavailable".into(),
                    ),
                    None => match Peer::start(Arc::clone(&cancelled)) {
                        Ok(started) => peer.insert(started).perform(slot, job),
                        Err(error) => {
                            connection_lost = error.contains("CLEANUP_PENDING");
                            if connection_lost {
                                shutdown_error = Some(error.clone());
                            }
                            before_peer_error(&job, error)
                        }
                    },
                };
                let failure = peer.as_mut().and_then(|peer| peer.failure.clone());
                if results
                    .send(Completion {
                        slot,
                        result,
                        failure: failure.clone(),
                    })
                    .is_err()
                {
                    break;
                }
                SignalToUI::set_ui_signal();
                if let Some(error) = failure {
                    connection_lost = true;
                    if let Some(peer) = peer.take()
                        && let Err(error) = peer.close_after_failure(&error)
                    {
                        shutdown_error = Some(error);
                    }
                }
            }
            match shutdown_error {
                Some(error) => Err(error),
                None => peer.map_or(Ok(()), Peer::close),
            }
        })?;
        Ok(Self {
            jobs: Some(jobs),
            completions,
            stopping,
            thread,
        })
    }

    pub fn send(&self, slot: usize, job: Job) -> Result<(), WorkerSubmitError> {
        if self.stopping.load(Ordering::Acquire) {
            return Err(WorkerSubmitError::Closed);
        }
        self.jobs
            .as_ref()
            .ok_or(WorkerSubmitError::Closed)?
            .try_send((slot, job))
            .map_err(|error| match error {
                TrySendError::Full(_) => WorkerSubmitError::Busy,
                TrySendError::Disconnected(_) => WorkerSubmitError::Closed,
            })
    }

    #[cfg(test)]
    pub(super) fn queued_completion_fixture(
        completion: Option<Completion>,
    ) -> (Self, Receiver<(usize, Job)>) {
        let (jobs, requests) = mpsc::sync_channel(1);
        let (results, completions) = mpsc::channel();
        if let Some(completion) = completion {
            assert!(results.send(completion).is_ok());
        }
        (
            Self {
                jobs: Some(jobs),
                completions,
                stopping: Arc::new(AtomicBool::new(false)),
                thread: thread::spawn(|| Ok(())),
            },
            requests,
        )
    }

    pub fn try_receive(&self) -> Result<Option<Completion>, ()> {
        match self.completions.try_recv() {
            Ok(completion) => Ok(Some(completion)),
            Err(TryRecvError::Empty) => Ok(None),
            Err(TryRecvError::Disconnected) => Err(()),
        }
    }

    pub fn stop(&mut self) {
        self.stopping.store(true, Ordering::Release);
        self.jobs.take();
    }

    pub fn is_finished(&self) -> bool {
        self.thread.is_finished()
    }

    pub fn finish(self) -> Result<(), String> {
        self.thread
            .join()
            .unwrap_or_else(|_| Err("MSS · CLEANUP_PENDING · Desktop worker failed".into()))
    }
}

impl Drop for Stdio {
    fn drop(&mut self) {
        self.stopping.store(true, Ordering::Release);
        self.requests.take();
        self.cancellation.cancel();
    }
}

struct Stdio {
    requests: Option<SyncSender<Exchange>>,
    stopping: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
    worker_joined: bool,
    cancellation: PipeCancellation,
}

struct Exchange {
    message: String,
    response: Option<(u64, u64)>,
    deadline: Instant,
    reply: SyncSender<Result<Option<JsonValue>, String>>,
}

impl Stdio {
    fn open(
        input: impl Write + Send + 'static,
        output: impl Read + Send + 'static,
        cancellation: &mut PipeCancellation,
    ) -> io::Result<Self> {
        let (sender, requests) = mpsc::sync_channel::<Exchange>(1);
        let stopping = Arc::new(AtomicBool::new(false));
        let cancelled = Arc::clone(&stopping);
        let worker = thread::Builder::new().spawn(move || {
            let mut input = Interruptible {
                pipe: input,
                stopping: &cancelled,
                deadline: None,
            };
            let mut output = BufReader::new(Interruptible {
                pipe: output,
                stopping: &cancelled,
                deadline: None,
            });
            for request in requests {
                input.deadline = Some(request.deadline);
                output.get_mut().deadline = Some(request.deadline);
                let response = exchange(&mut input, &mut output, &request);
                let failed = response.is_err();
                if request.reply.send(response).is_err() || failed {
                    break;
                }
            }
        })?;
        Ok(Self {
            requests: Some(sender),
            stopping,
            thread: Some(worker),
            worker_joined: false,
            cancellation: std::mem::take(cancellation),
        })
    }

    fn request(
        &self,
        message: String,
        response: Option<(u64, u64)>,
        deadline: Instant,
        stopping: &AtomicBool,
    ) -> Result<Option<JsonValue>, PipeFailure> {
        if stopping.load(Ordering::Acquire) || Instant::now() >= deadline {
            return Err(PipeFailure::BeforeDispatch(
                "Request budget ended before dispatch",
            ));
        }
        let (reply, result) = mpsc::sync_channel(1);
        self.requests
            .as_ref()
            .ok_or(PipeFailure::Closed)?
            .try_send(Exchange {
                message,
                response,
                deadline,
                reply,
            })
            .map_err(|_| PipeFailure::Closed)?;
        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() || stopping.load(Ordering::Acquire) {
                return Err(PipeFailure::AfterDispatch(
                    "Request stopped before a reply was confirmed".into(),
                ));
            }
            match result.recv_timeout(remaining.min(POLL_INTERVAL)) {
                Ok(result) => return result.map_err(PipeFailure::AfterDispatch),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => {
                    return Err(PipeFailure::AfterDispatch(
                        "Pipe closed before a reply was confirmed".into(),
                    ));
                }
            }
        }
    }

    fn stop(&mut self, deadline: Instant) -> bool {
        self.stopping.store(true, Ordering::Release);
        self.requests.take();
        loop {
            if let Some(joined) = self.poll_stop() {
                return joined;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return false;
            }
            thread::sleep(remaining.min(POLL_INTERVAL));
        }
    }

    fn poll_stop(&mut self) -> Option<bool> {
        if self
            .thread
            .as_ref()
            .is_some_and(|worker| !worker.is_finished())
        {
            // Keep both handles while the worker owns outstanding I/O. A subsequent poll can retry
            // cancellation if a read or write became pending concurrently with the previous poll.
            self.cancellation.cancel();
            return None;
        }
        if let Some(worker) = self.thread.take() {
            self.worker_joined = worker.join().is_ok();
            // The original stdin was retained by the worker and is closed after join. Close the
            // duplicate too so the router receives EOF even if the initial stop budget elapsed.
            self.cancellation.close_stdin();
        }
        Some(self.worker_joined)
    }

    fn router_output_after_stop(&mut self) -> Option<std::process::ChildStdout> {
        // The retained pipe may only be read after the exchange worker has joined.
        if self.thread.is_none() {
            return self.cancellation.take_stdout();
        }
        None
    }
}

#[derive(Debug)]
enum PipeFailure {
    BeforeDispatch(&'static str),
    Closed,
    AfterDispatch(String),
}

impl PipeFailure {
    fn classify(self, mutation: bool) -> (String, bool) {
        match self {
            Self::BeforeDispatch(error) => (format!("MSS · NOT_DISPATCHED · {error}"), false),
            Self::Closed => ("MSS · TRANSPORT_LOST · stdio unavailable".into(), true),
            Self::AfterDispatch(error) => {
                let code = if mutation {
                    "OUTCOME_UNKNOWN"
                } else {
                    "TRANSPORT_LOST"
                };
                (format!("MSS · {code} · {error}"), true)
            }
        }
    }
}

fn exchange(
    input: &mut impl Write,
    output: &mut impl BufRead,
    request: &Exchange,
) -> Result<Option<JsonValue>, String> {
    writeln!(input, "{}", request.message)
        .and_then(|_| input.flush())
        .map_err(|error| format!("MSS MCP write: {error}"))?;
    let Some((id, limit)) = request.response else {
        return Ok(None);
    };
    loop {
        let mut line = Vec::new();
        (&mut *output)
            .take(limit)
            .read_until(b'\n', &mut line)
            .map_err(|error| format!("MSS MCP read: {error}"))?;
        if line.last() != Some(&b'\n') {
            return Err("MSS MCP closed or returned an oversized response".into());
        }
        if Instant::now() >= request.deadline {
            return Err("MSS MCP reply deadline elapsed".into());
        }
        let reply = parse_reply(&line)?;
        if reply.get("id").is_none()
            && reply
                .get("method")
                .and_then(JsonValue::as_str)
                .is_some_and(|method| method.starts_with("notifications/"))
        {
            continue;
        }
        if reply.get("id").and_then(JsonValue::as_u64) != Some(id)
            || reply.get("jsonrpc").and_then(JsonValue::as_str) != Some("2.0")
        {
            return Err("MSS MCP response ID did not match the request".into());
        }
        return Ok(Some(reply));
    }
}

fn take_reply_field(reply: &mut JsonValue, field: &str) -> Option<JsonValue> {
    reply.as_object_mut()?.remove(field)
}

fn parse_reply(line: &[u8]) -> Result<JsonValue, String> {
    let text = std::str::from_utf8(line).map_err(|_| "MSS MCP returned invalid UTF-8")?;
    JsonValue::deserialize_json_strict(text).map_err(|_| "MSS MCP returned invalid JSON".into())
}

struct Interruptible<'a, T> {
    pipe: T,
    stopping: &'a AtomicBool,
    deadline: Option<Instant>,
}

impl<T> Interruptible<'_, T> {
    fn check(&self) -> io::Result<()> {
        if self.stopping.load(Ordering::Acquire)
            || self
                .deadline
                .is_some_and(|deadline| Instant::now() >= deadline)
        {
            return Err(io::Error::other("MSS MCP pipe stopped"));
        }
        Ok(())
    }
}

impl<T: Read> Read for Interruptible<'_, T> {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        self.check()?;
        self.pipe.read(bytes)
    }
}

impl<T: Write> Write for Interruptible<'_, T> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.check()?;
        self.pipe.write(bytes)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.check()?;
        self.pipe.flush()
    }
}

#[derive(Default)]
struct PipeCancellation {
    #[cfg(windows)]
    stdin: Option<std::os::windows::io::OwnedHandle>,
    #[cfg(windows)]
    stdout: Option<std::os::windows::io::OwnedHandle>,
}

impl PipeCancellation {
    fn for_child(
        _input: &std::process::ChildStdin,
        _output: &std::process::ChildStdout,
    ) -> io::Result<Self> {
        #[cfg(windows)]
        {
            use std::os::windows::io::AsHandle;

            Ok(Self {
                stdin: Some(_input.as_handle().try_clone_to_owned()?),
                stdout: Some(_output.as_handle().try_clone_to_owned()?),
            })
        }
        #[cfg(not(windows))]
        Ok(Self::default())
    }

    fn close_stdin(&mut self) {
        #[cfg(windows)]
        self.stdin.take();
    }

    fn take_stdout(&mut self) -> Option<std::process::ChildStdout> {
        #[cfg(windows)]
        {
            self.stdout.take().map(std::process::ChildStdout::from)
        }
        #[cfg(not(windows))]
        None
    }

    fn cancel(&self) {
        #[cfg(windows)]
        {
            use std::os::windows::io::{AsRawHandle, RawHandle};

            #[link(name = "kernel32")]
            unsafe extern "system" {
                fn CancelIoEx(file: RawHandle, overlapped: *mut std::ffi::c_void) -> i32;
            }

            for handle in self.stdin.iter().chain(self.stdout.iter()) {
                // These are retained handles to the private pipes Rust opens in overlapped
                // mode. Rust std owns the pending buffers until the completion callback.
                unsafe { CancelIoEx(handle.as_raw_handle(), std::ptr::null_mut()) };
            }
        }
    }
}

struct Peer {
    child: Child,
    stdio: Stdio,
    stopping: Arc<AtomicBool>,
    deadline: Instant,
    failure: Option<String>,
    sequence: u64,
    retained_grab_metadata_only: bool,
    frame_sequence_supported: bool,
    recording_root: PathBuf,
    recordings: HashMap<usize, (String, Recording)>,
}

impl Peer {
    fn start(stopping: Arc<AtomicBool>) -> Result<Self, String> {
        let runtime = crate::runtime_paths::RuntimePaths::resolve()?;
        let python = runtime.python()?;
        let recording_root = runtime.proof("human-action-recording")?;
        let root = &runtime.code;
        let mut command = Command::new(python);
        command
            .args(["-I", "-B"])
            .arg(root.join("MSS_MCP/tools/mss_universal.py"))
            .current_dir(root)
            .env("MSS_DATA_ROOT", &runtime.data)
            .stdin(StdioConfig::piped())
            .stdout(StdioConfig::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }
        let mut child = command
            .spawn()
            .map_err(|error| format!("MSS MCP start: {error}"))?;
        let stdio = open_router_stdio(&mut child, ROUTER_CLOSE_TIMEOUT, Stdio::open)?;
        let mut peer = Self {
            child,
            stdio,
            stopping,
            deadline: Instant::now() + Duration::from_secs(6),
            failure: None,
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root,
            recordings: HashMap::new(),
        };
        if let Err(error) = peer.initialize() {
            return Err(match peer.close() {
                Ok(()) => error,
                Err(cleanup) => format!("{error} · {cleanup}"),
            });
        }
        Ok(peer)
    }

    fn initialize(&mut self) -> Result<(), String> {
        let initialization = self.request_bounded(
            "initialize",
            r#"{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"MSS Desktop","version":"0.1"}}"#,
            MAX_REPLY_BYTES,
            false,
        )?;
        let experimental = initialization
            .get("capabilities")
            .and_then(|value| value.get("experimental"));
        let supports = |name| {
            experimental
                .and_then(|value| value.get(name))
                .is_some_and(|value| value.as_object().is_some())
        };
        self.retained_grab_metadata_only = supports(RETAINED_GRAB_METADATA_CAPABILITY);
        self.frame_sequence_supported = supports(FRAME_SEQUENCE_CAPABILITY);
        self.exchange(
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#.into(),
            None,
            false,
        )?;
        Ok(())
    }

    fn exchange(
        &mut self,
        message: String,
        response: Option<(u64, u64)>,
        mutation: bool,
    ) -> Result<Option<JsonValue>, String> {
        if self.failure.is_some() {
            return Err("MSS · NOT_DISPATCHED · stdio connection already lost".into());
        }
        self.stdio
            .request(message, response, self.deadline, &self.stopping)
            .map_err(|failure| {
                let (message, terminal) = failure.classify(mutation);
                if terminal {
                    self.failure = Some(message.clone());
                }
                message
            })
    }

    fn request_bounded(
        &mut self,
        method: &str,
        params: &str,
        limit: u64,
        mutation: bool,
    ) -> Result<JsonValue, String> {
        self.sequence += 1;
        let id = self.sequence;
        let reply = self.exchange(
            format!(r#"{{"jsonrpc":"2.0","id":{id},"method":"{method}","params":{params}}}"#),
            Some((id, limit)),
            mutation,
        )?;
        let mut reply = reply.expect("request expects a reply");
        if let Some(result) = take_reply_field(&mut reply, "result") {
            return Ok(result);
        }
        if matches!(
            reply.get("error").and_then(|error| error.get("code")),
            Some(JsonValue::I64(-32602..=-32600))
        ) {
            return Err("MSS · NOT_DISPATCHED · MCP rejected the request".into());
        }
        Err(self.unconfirmed("MCP did not confirm the request result", mutation))
    }

    fn unconfirmed(&mut self, reason: &str, mutation: bool) -> String {
        let (error, _) = PipeFailure::AfterDispatch(reason.into()).classify(mutation);
        self.failure = Some(error.clone());
        error
    }

    fn tool(&mut self, name: &str, arguments: &str) -> Result<JsonValue, String> {
        self.call_tool(name, arguments, None)
            .map_err(ToolCallError::message)
    }

    fn call_tool(
        &mut self,
        name: &str,
        arguments: &str,
        attachment_id: Option<&str>,
    ) -> Result<JsonValue, ToolCallError> {
        self.call_tool_with_limit(name, arguments, attachment_id, MAX_REPLY_BYTES)
    }

    fn call_tool_with_limit(
        &mut self,
        name: &str,
        arguments: &str,
        attachment_id: Option<&str>,
        limit: u64,
    ) -> Result<JsonValue, ToolCallError> {
        let mutating = matches!(
            name,
            "mss_launch_app"
                | "mss_attach_app"
                | "mss_detach_app"
                | "mss_close_app"
                | "mss_recheck_cleanup"
                | "mss_resize"
                | "mss_ui_key"
                | "mss_ui_mouse"
                | "mss_ui_type"
                | "mss_save_document"
        );
        let mut reply = self.request_bounded(
            "tools/call",
            &format!(r#"{{"name":"{name}","arguments":{arguments}}}"#),
            limit,
            mutating,
        )?;
        let value = take_reply_field(&mut reply, "structuredContent").or_else(|| {
            let text = reply
                .get("content")?
                .as_array()?
                .iter()
                .find_map(|part| part.get("text")?.as_str())?;
            JsonValue::deserialize_json_strict(text).ok()
        });
        let owner_cleanup = matches!(name, "mss_close_app" | "mss_recheck_cleanup");
        let scoped_lifecycle = attachment_id.is_some() || owner_cleanup;
        let value = value
            .filter(|value| value.as_object().is_some())
            .ok_or_else(|| {
                let reason = "MCP tool returned no usable result";
                if scoped_lifecycle {
                    ToolCallError::unverified_scoped_result(reason)
                } else {
                    self.unconfirmed(reason, mutating).into()
                }
            })?;
        let is_error = reply.get("isError");
        if owner_cleanup && !matches!(is_error, Some(JsonValue::Bool(_))) {
            return Err(ToolCallError::unverified_scoped_result(
                "MCP did not confirm the cleanup result",
            ));
        }
        if let Some(id) = attachment_id
            && (!matches!(is_error, Some(JsonValue::Bool(_)))
                || value
                    .get("app_id")
                    .is_some_and(|field| field.as_str() != Some(id))
                || value
                    .get("owner")
                    .is_some_and(|field| field != &JsonValue::Bool(false)))
        {
            return Err(ToolCallError::unverified_scoped_result(
                "MCP did not confirm the attachment reply identity or outcome",
            ));
        }
        if is_error.is_some_and(|flag| !matches!(flag, JsonValue::Bool(_))) {
            return Err(self
                .unconfirmed("MCP tool returned an invalid isError flag", mutating)
                .into());
        }
        let code = value.get("code").and_then(JsonValue::as_str);
        if name == "mss_launch_app"
            && (code == Some("CLEANUP_PENDING")
                || value.get("state").and_then(JsonValue::as_str) == Some("CLEANUP_PENDING")
                || value
                    .get("cleanup_publication")
                    .is_some_and(|field| field.as_str() != Some("VERIFIED")))
        {
            return Err(if is_error == Some(&JsonValue::Bool(true)) {
                ToolCallError::LaunchCleanupPending(value)
            } else {
                ToolCallError::unverified_scoped_result(
                    "MCP did not confirm the launch cleanup disposition",
                )
            });
        }
        if matches!(is_error, Some(JsonValue::Bool(true))) {
            if mutating && matches!(code, None | Some("MSS_ERROR")) {
                let reason = "MCP tool did not confirm mutation outcome";
                return Err(if scoped_lifecycle {
                    ToolCallError::unverified_scoped_result(reason)
                } else {
                    self.unconfirmed(reason, true).into()
                });
            }
            if mutating
                && code == Some("STALE_FRAME")
                && (name != "mss_ui_mouse"
                    || !self.frame_sequence_supported
                    || value.get("operation_code").and_then(JsonValue::as_str) != code
                    || value.get("operation_state").and_then(JsonValue::as_str)
                        != Some("CANCELLED")
                    || value.get("effect").and_then(JsonValue::as_str) != Some("NOT_DISPATCHED"))
            {
                return Err(self
                    .unconfirmed("MCP did not confirm the stale-frame refusal", true)
                    .into());
            }
            if mutating
                && matches!(name, "mss_ui_mouse" | "mss_ui_key")
                && code == Some("STALE_GEOMETRY")
            {
                return Err(
                    if confirmed_failed_operation(&value, "STALE_GEOMETRY", "NOT_VERIFIED")
                        && value.get("native_ack").is_none()
                    {
                        ToolCallError::Other(STALE_INPUT_GEOMETRY.into())
                    } else {
                        ToolCallError::unverified_scoped_result(
                            "Input geometry refusal was not confirmed",
                        )
                    },
                );
            }
            let storage_code = match (name, code) {
                ("mss_resize", Some("STORAGE_PRESSURE")) => Some("STORAGE_PRESSURE"),
                ("mss_resize", Some("STORAGE_QUOTA_EXHAUSTED")) => Some("STORAGE_QUOTA_EXHAUSTED"),
                ("mss_resize", Some("STORAGE_QUOTA_UNVERIFIED")) => {
                    Some("STORAGE_QUOTA_UNVERIFIED")
                }
                ("mss_resize", Some("STORAGE_UNVERIFIED")) => Some("STORAGE_UNVERIFIED"),
                _ => None,
            };
            if let Some(code) = storage_code {
                return Err(if confirmed_failed_operation(&value, code, "NOT_APPLIED") {
                    ToolCallError::ResizeStorageRefused(code)
                } else {
                    ToolCallError::unverified_scoped_result(
                        "Resize storage refusal was not confirmed",
                    )
                });
            }
            let code = code.unwrap_or("TOOL_ERROR").into();
            return Err(
                if (name == "mss_resize" && resize_control_lost(&value))
                    || (matches!(name, "mss_ui_mouse" | "mss_ui_key")
                        && raw_input_control_lost(&value))
                {
                    ToolCallError::ControlLost(code)
                } else {
                    ToolCallError::Refused(code)
                },
            );
        }
        Ok(value)
    }

    fn perform(&mut self, slot: usize, job: Job) -> Result<Reply, String> {
        // The job budget covers all its RPCs, including preflight and readback.
        let seconds = match job {
            Job::Launch(_)
            | Job::Close(_)
            | Job::Detach(_)
            | Job::RecoverAttachment(_)
            | Job::RecheckOwnedClose(_)
            | Job::RecheckOwnedLaunch(_) => 90,
            Job::Resize { .. } | Job::Input { .. } | Job::Recording { .. } => 60,
            Job::Preview { .. }
            | Job::Attach { .. }
            | Job::Discover(_)
            | Job::PrepareExplorer(_)
            | Job::SaveFromExplorer(_) => 35,
        };
        self.deadline = Instant::now() + Duration::from_secs(seconds);
        match job {
            Job::Launch(profile) => self.launch(profile),
            Job::Attach { id, profile } => self.attach(&id, profile),
            Job::Discover(profile) => self.discover(profile).map(Reply::Discovered),
            Job::PrepareExplorer(session) => {
                Ok(Reply::ExplorerReady(self.prepare_explorer(session)))
            }
            Job::SaveFromExplorer(choice) => {
                Ok(Reply::ExplorerSaved(self.save_from_explorer(choice)))
            }
            Job::Detach(session) => Ok(self.disconnect(slot, &session, false)),
            Job::RecoverAttachment(id) => self.recover_attachment(&id),
            Job::Resize { session, size } => {
                let result = self.resize(&session, size);
                Ok(self.recording_session_reply(slot, &session, result))
            }
            Job::Preview {
                session,
                previous_sha256,
                previous_resize,
            } => {
                let result = self.preview(&session, previous_sha256.as_deref(), previous_resize);
                match result {
                    Err(ToolCallError::Refused(code)) if code == "CAPTURE_UNVERIFIED" => {
                        let recording = self.finish_recording(
                            slot,
                            &session,
                            "REMOTE_UNAVAILABLE",
                            Some("MSS · CAPTURE_UNVERIFIED"),
                        );
                        Ok(Reply::PreviewUnavailable {
                            code: "CAPTURE_UNVERIFIED",
                            previous_resize,
                            recording,
                        })
                    }
                    Err(ToolCallError::Refused(code))
                        if code == "STALE_GEOMETRY" && previous_resize.is_some() =>
                    {
                        Ok(Reply::PreviewUnavailable {
                            code: "STALE_GEOMETRY",
                            previous_resize: None,
                            recording: None,
                        })
                    }
                    result => Ok(self.recording_session_reply(
                        slot,
                        &session,
                        result.map_err(ToolCallError::message),
                    )),
                }
            }
            Job::Input {
                session,
                geometry,
                frame_sequence,
                event,
            } => Ok(self.input_with_recording(slot, &session, geometry, frame_sequence, event)),
            Job::Recording { session, command } => {
                let session = session.as_ref();
                let result = self.record(slot, session, command);
                Ok(result.unwrap_or_else(|message| {
                    Reply::Recording(Err(RecordingFailure::after_request(
                        message,
                        session,
                        self.recordings.get(&slot),
                    )))
                }))
            }
            Job::Close(session) => Ok(self.disconnect(slot, &session, true)),
            Job::RecheckOwnedClose(session) => Ok(self.recheck_owned_close(&session)),
            Job::RecheckOwnedLaunch(launch) => {
                let reply = self.recheck_owned_cleanup(
                    &launch.id,
                    launch.pid,
                    launch.birth.as_deref(),
                    Some(launch.profile),
                );
                Ok(match reply {
                    Reply::Disconnected { error, .. } => {
                        Reply::OwnedLaunchCleanupSettled { launch, error }
                    }
                    reply => reply,
                })
            }
        }
    }

    fn prepare_explorer(&mut self, session: Option<Session>) -> Result<ExplorerDialog, String> {
        let catalogue = if let Some(session) = session.as_ref() {
            if !session.owner {
                return Err("Only the owner can save an MSS Writer document".into());
            }
            vec![SaveFolder {
                app_id: session.id.clone(),
                profile: "Writer".into(),
                state: "READY".into(),
            }]
        } else {
            let reply = self.tool("mss_list_save_folders", "{}")?;
            let folders = parse_save_folders(&reply)?;
            if folders.len() > 32 {
                return Err("The available folders exceed the MSS Explorer limit of 32".into());
            }
            folders
        };

        let target = if let Some(session) = session {
            let reply = self.tool("mss_document_state", &app_argument(&session.id))?;
            Some(parse_document_target(session, &reply)?)
        } else {
            None
        };
        let mut folders = Vec::with_capacity(catalogue.len());
        for folder in catalogue {
            let reply = self.tool("mss_list_saved_files", &app_argument(&folder.app_id))?;
            folders.push(ExplorerFolder {
                label: format!("{} · {} · {}", folder.profile, folder.state, folder.app_id),
                files: parse_saved_files(&folder.app_id, &reply)?,
                id: folder.app_id,
            });
        }
        if self.stopping.load(Ordering::Acquire) {
            return Err("Desktop is closing".into());
        }
        ExplorerDialog::start(target, folders, &self.stopping)
    }

    fn save_from_explorer(&mut self, choice: SaveSelection) -> Result<String, String> {
        let arguments = JsonValue::Object(
            [
                (
                    "app_id".into(),
                    JsonValue::String(choice.target.session.id.clone()),
                ),
                (
                    "document_id".into(),
                    JsonValue::String(choice.target.document_id.clone()),
                ),
                (
                    "expected_revision".into(),
                    JsonValue::String(choice.target.revision.clone()),
                ),
                (
                    "filename".into(),
                    JsonValue::String(choice.filename.clone()),
                ),
            ]
            .into(),
        )
        .serialize_json();
        let reply = self.tool("mss_save_document", &arguments)?;
        let Some(bytes) = confirmed_explorer_save(&choice, &reply) else {
            return Err(self.unconfirmed("MCP did not confirm the exact document save", true));
        };
        Ok(format!("Saved {} · {bytes} bytes", choice.filename))
    }

    fn disconnect(&mut self, slot: usize, session: &Session, close: bool) -> Reply {
        // Send the lifecycle request while its peer and budget are available.
        let result = if close {
            self.close_app(&session.id, Some(session.pid), session.birth.as_deref())
                .map_err(ToolCallError::Other)
        } else {
            self.detach(&session.id)
                .map(|()| DisconnectOutcome::Detached)
        };
        let attachment_pending =
            matches!(&result, Err(ToolCallError::Refused(code)) if code == "CLEANUP_PENDING");
        let result = result.map_err(ToolCallError::message);
        let recording = if self.active_recording(slot, session) {
            let mut evidence = Evidence {
                errors: vec!["Final PNG and UI tree were not collected during Close/Detach".into()],
                ..Evidence::default()
            };
            let reason = match &result {
                Ok(DisconnectOutcome::Closed) => "APP_CLOSED",
                Ok(DisconnectOutcome::Detached) => "VIEW_DETACHED",
                Ok(DisconnectOutcome::FailedClosed) => {
                    evidence.errors.push(FAILED_CLOSED_NOTICE.into());
                    "APP_FAILED_CLOSED"
                }
                Err(error) => {
                    evidence.errors.push(error.clone());
                    "DISCONNECT_UNVERIFIED"
                }
            };
            self.finalize_recording(slot, evidence, reason)
        } else {
            None
        };
        match result {
            Ok(outcome) => Reply::Disconnected {
                recording,
                error: (outcome == DisconnectOutcome::FailedClosed)
                    .then(|| FAILED_CLOSED_NOTICE.into()),
            },
            Err(error)
                if close && (is_outcome_unknown(&error) || error == "MSS · CLEANUP_PENDING") =>
            {
                Reply::OwnedCloseUnconfirmed { error, recording }
            }
            Err(_) if attachment_pending => Reply::AttachmentCleanupPending {
                id: session.id.clone(),
                recording,
            },
            Err(error) if !close && is_outcome_unknown(&error) => Reply::AttachmentUnverified {
                id: session.id.clone(),
                error,
                recording,
            },
            Err(error) => Reply::SessionError { error, recording },
        }
    }

    fn recheck_owned_close(&mut self, session: &Session) -> Reply {
        if !session.owner {
            return Reply::OwnedCloseCheckUnverified("MSS · OWNER_REQUIRED".into());
        }
        self.recheck_owned_cleanup(
            &session.id,
            Some(session.pid),
            session.birth.as_deref(),
            None,
        )
    }

    fn recheck_owned_cleanup(
        &mut self,
        id: &str,
        pid: Option<u64>,
        birth: Option<&str>,
        launch_profile: Option<&str>,
    ) -> Reply {
        let result = match self.tool("mss_recheck_cleanup", &app_argument(id)) {
            Ok(result) => result,
            Err(error) => return Reply::OwnedCloseCheckUnverified(error),
        };
        let field = |name| result.get(name).and_then(JsonValue::as_str);
        if result.get("source_evidence").is_some()
            || !matches_process_birth(&result, birth)
            || launch_profile.is_some_and(|profile| {
                field("profile") != Some(profile)
                    || result.get("startup_failed") != Some(&JsonValue::Bool(true))
                    || result
                        .get("owner")
                        .is_some_and(|owner| owner != &JsonValue::Bool(true))
            })
        {
            return Reply::OwnedCloseCheckUnverified(
                "MSS · OUTCOME_UNKNOWN · Cleanup did not identify the selected process".into(),
            );
        }

        match confirm_app_closed(&result, id, pid, birth) {
            Ok(outcome) if field("cleanup_publication") == Some("VERIFIED") => {
                Reply::Disconnected {
                    error: (outcome == DisconnectOutcome::FailedClosed)
                        .then(|| FAILED_CLOSED_NOTICE.into()),
                    recording: None,
                }
            }
            Err(error) if is_outcome_unknown(&error) => Reply::OwnedCloseCheckUnverified(error),
            Err(error)
                if error == "MSS · CLEANUP_PENDING"
                    && (result.get("cleanup_publication").is_none()
                        || field("cleanup_publication") == Some("NOT_VERIFIED"))
                    && field("cleanup_reason").is_some_and(|reason| !reason.trim().is_empty()) =>
            {
                Reply::OwnedCloseUnconfirmed {
                    error,
                    recording: None,
                }
            }
            _ => Reply::OwnedCloseCheckUnverified(
                "MSS · OUTCOME_UNKNOWN · Cleanup publication is unconfirmed".into(),
            ),
        }
    }

    fn recording_session_reply(
        &mut self,
        slot: usize,
        session: &Session,
        result: Result<Reply, String>,
    ) -> Reply {
        match result {
            Ok(mut reply) => {
                match &mut reply {
                    Reply::PreviewDowngraded { recording, .. } => {
                        *recording = self.finish_recording(
                            slot,
                            session,
                            "PREVIEW_ONLY",
                            Some("MSS · Human View control unavailable"),
                        );
                    }
                    Reply::ResizeReadbackUnavailable {
                        error, recording, ..
                    } => {
                        *recording =
                            self.finish_recording(slot, session, "REMOTE_UNAVAILABLE", Some(error));
                    }
                    _ => {}
                }
                reply
            }
            Err(error) => {
                let recording =
                    self.finish_recording(slot, session, "REMOTE_UNAVAILABLE", Some(&error));
                Reply::SessionError { error, recording }
            }
        }
    }

    fn launch(&mut self, profile: &'static str) -> Result<Reply, String> {
        let app = match self.call_tool(
            "mss_launch_app",
            &format!(r#"{{"profile":{}}}"#, profile.serialize_json()),
            None,
        ) {
            Ok(app) => app,
            Err(ToolCallError::LaunchCleanupPending(record)) => {
                return Ok(match PendingOwnedLaunch::from_refusal(profile, &record) {
                    Some(pending) => Reply::OwnedLaunchCleanupPending(pending),
                    None => Reply::OwnedCloseCheckUnverified(
                        "MSS · OUTCOME_UNKNOWN · Launch cleanup identity is unverified".into(),
                    ),
                });
            }
            Err(error) => {
                let error = error.message();
                if is_outcome_unknown(&error) {
                    return Ok(Reply::OwnedCloseCheckUnverified(error));
                }
                return Err(error);
            }
        };
        let id = app
            .get("app_id")
            .and_then(JsonValue::as_str)
            .filter(|id| valid_app_id(id));
        let Some(id) = id.filter(|_| app.get("state").and_then(JsonValue::as_str) == Some("READY"))
        else {
            return Ok(Reply::OwnedCloseCheckUnverified(
                "MSS · OUTCOME_UNKNOWN · Launch did not return an owned READY app".into(),
            ));
        };
        let original = match self.session_from_record(&app, id, Some(profile), true) {
            Ok(session) => return Ok(Reply::Connected(session)),
            Err(error) => error,
        };
        let unverified = |detail| {
            let error =
                format!("MSS · OUTCOME_UNKNOWN · Owned launch cleanup is unverified · {detail}");
            match PendingOwnedLaunch::from_ready(profile, &app) {
                Some(launch) => Reply::OwnedLaunchCleanupUnverified { launch, error },
                None => Reply::OwnedCloseCheckUnverified(error),
            }
        };
        if self.failure.is_some() {
            // READY was already returned, but the original connection cannot prove cleanup.
            return Ok(unverified(original));
        }
        match self.close_app(
            id,
            app.get("pid").and_then(JsonValue::as_u64),
            app_birth_utc(&app),
        ) {
            Ok(DisconnectOutcome::FailedClosed) => {
                Err(format!("{FAILED_CLOSED_NOTICE} · {original}"))
            }
            Ok(_) => Err(original),
            Err(cleanup) if self.failure.is_some() => {
                Ok(unverified(format!("{cleanup} · {original}")))
            }
            Err(cleanup) => Err(format!("{cleanup} · {original}")),
        }
    }

    fn attach(&mut self, id: &str, profile: Option<&str>) -> Result<Reply, String> {
        if !valid_app_id(id) {
            return Err("Enter a valid MSS App ID".into());
        }
        let app = match self.call_tool("mss_attach_app", &app_argument(id), Some(id)) {
            Ok(app) => app,
            Err(ToolCallError::Refused(code)) if code == "CLEANUP_PENDING" => {
                return Ok(Reply::AttachmentCleanupPending {
                    id: id.into(),
                    recording: None,
                });
            }
            Err(error) => return Self::attachment_failure(id, error.message()),
        };
        if app.get("app_id").and_then(JsonValue::as_str) != Some(id)
            || app.get("owner") != Some(&JsonValue::Bool(false))
        {
            return Self::attachment_failure(
                id,
                ToolCallError::unverified_scoped_result(
                    "MCP did not confirm the selected participant attachment",
                )
                .message(),
            );
        }
        let mode = app.get("mode").and_then(JsonValue::as_str);
        let session = if matches!(mode, Some("read" | "control")) {
            self.session_from_record(&app, id, profile, false)
        } else {
            Err("MSS did not confirm sharing permission".into())
        };
        match session {
            Ok(session) => Ok(Reply::Connected(session)),
            Err(error) => match self.recover_attachment(id) {
                Ok(Reply::AttachmentReleased(_)) => Err(error),
                Ok(reply) => Ok(reply),
                Err(cleanup) => Self::attachment_failure(
                    id,
                    format!(
                        "MSS · OUTCOME_UNKNOWN · Attachment rollback was not confirmed · {cleanup}"
                    ),
                ),
            },
        }
    }

    fn discover(&mut self, profile: Option<&str>) -> Result<Vec<(String, u64)>, String> {
        let result =
            match self.call_tool("mss_list_instances", r#"{"shared_ready_only":true}"#, None) {
                Ok(result) => result,
                Err(ToolCallError::Refused(code)) if code == "INVALID_ARGUMENT" => {
                    // Older routers expose the same discovery tool without the optional scope.
                    self.tool("mss_list_instances", "{}")?
                }
                Err(error) => return Err(error.message()),
            };
        let rows = result
            .get("instances")
            .and_then(JsonValue::as_array)
            .ok_or("MSS instance list is unavailable")?;
        Ok(rows
            .iter()
            .filter_map(|row| {
                if profile.is_some_and(|profile| {
                    row.get("profile").and_then(JsonValue::as_str) != Some(profile)
                }) || row.get("state")?.as_str()? != "READY"
                    || !matches!(row.get("share_mode")?.as_str()?, "read" | "control")
                {
                    return None;
                }
                let id = row.get("app_id")?.as_str()?;
                valid_app_id(id).then_some((id.to_owned(), row.get("pid")?.as_u64()?))
            })
            .collect())
    }

    fn attachment_failure(id: &str, error: String) -> Result<Reply, String> {
        if is_outcome_unknown(&error) {
            Ok(Reply::AttachmentUnverified {
                id: id.into(),
                error,
                recording: None,
            })
        } else {
            Err(error)
        }
    }

    fn recover_attachment(&mut self, id: &str) -> Result<Reply, String> {
        match self.detach(id) {
            Ok(()) => Ok(Reply::AttachmentReleased(id.into())),
            Err(ToolCallError::Refused(code)) if code == "CLEANUP_PENDING" => {
                Ok(Reply::AttachmentCleanupPending {
                    id: id.into(),
                    recording: None,
                })
            }
            Err(error) => Self::attachment_failure(id, error.message()),
        }
    }

    fn detach(&mut self, id: &str) -> Result<(), ToolCallError> {
        let result = match self.call_tool("mss_detach_app", &app_argument(id), Some(id)) {
            Err(ToolCallError::Refused(code))
                if matches!(code.as_str(), "NOT_ATTACHED" | "UNKNOWN_APP") =>
            {
                return Err(ToolCallError::unverified_scoped_result(&format!(
                    "Router did not confirm attachment release ({code})"
                )));
            }
            result => result?,
        };
        if result.get("app_id").and_then(JsonValue::as_str) == Some(id)
            && result.get("state").and_then(JsonValue::as_str) == Some("DETACHED")
            && result.get("app_closed") == Some(&JsonValue::Bool(false))
        {
            Ok(())
        } else {
            Err(ToolCallError::unverified_scoped_result(
                "MCP did not confirm detaching the selected participant",
            ))
        }
    }

    fn session_from_record(
        &mut self,
        app: &JsonValue,
        id: &str,
        profile: Option<&str>,
        owner: bool,
    ) -> Result<Session, String> {
        if app.get("app_id").and_then(JsonValue::as_str) != Some(id)
            || profile.is_some_and(|profile| {
                app.get("profile").and_then(JsonValue::as_str) != Some(profile)
            })
            || app.get("state").and_then(JsonValue::as_str) != Some("READY")
        {
            return Err("App ID or profile does not match this tab".into());
        }
        let pid = app
            .get("pid")
            .and_then(JsonValue::as_u64)
            .ok_or("Missing app PID")?;
        let artifacts = app
            .get("artifact_dir")
            .and_then(JsonValue::as_str)
            .and_then(|path| fs::canonicalize(path).ok())
            .ok_or("Missing app artifact directory")?;
        let status = self.tool(
            "mss_status",
            &format!(r#"{{"app_id":{}}}"#, id.serialize_json()),
        )?;
        if status.get("pid").and_then(JsonValue::as_u64) != Some(pid) {
            return Err("MSS launch and status process identities differ".into());
        }
        let window = implicit_window(&status)?;
        let resize_allowed = human_view_allowed(app, owner, "human_view_resize");
        Ok(Session {
            id: id.into(),
            pid,
            birth: app_birth_utc(app).map(str::to_owned),
            window,
            artifacts,
            owner,
            resize_allowed,
            input_allowed: resize_allowed && human_view_allowed(app, owner, "human_view_control"),
        })
    }

    fn input(
        &mut self,
        session: &Session,
        geometry: InputGeometry,
        frame_sequence: FrameSequence,
        tool: &str,
        args: &str,
    ) -> Result<(), ToolCallError> {
        if !session.input_allowed {
            return Err(ToolCallError::Other("MSS · CONTROL_REQUIRED".into()));
        }
        let binding = if tool == "mss_ui_mouse" {
            frame_sequence.argument(self.frame_sequence_supported)?
        } else {
            String::new()
        };
        let id = session.id.serialize_json();
        let window = session.window;
        let status = self.tool("mss_status", &app_argument(&session.id))?;
        check_mutation_status(&status, session.pid).map_err(|error| error.message().to_owned())?;
        if !geometry.matches(bound_window(&status, window)?) {
            return Err(ToolCallError::Other(STALE_INPUT_GEOMETRY.into()));
        }
        let user_seq = status
            .get("activity")
            .and_then(|activity| activity.get("user_seq"))
            .and_then(JsonValue::as_u64)
            .ok_or_else(|| ToolCallError::Other("MSS · ACTIVITY_UNVERIFIED".into()))?;
        let [width, height] = geometry.resize.layout;
        let dpi = geometry.resize.dpi;
        let base = format!(
            r#""app_id":{id},"w":{window},"wait":true,"if_user_seq":{user_seq},"if_layout_width":{width},"if_layout_height":{height},"if_dpi":{dpi}{binding}"#,
        );
        let receipt = self.call_tool(tool, &format!(r#"{{{base},{args}}}"#), None)?;
        let text = |key| receipt.get(key).and_then(JsonValue::as_str);
        // Preview.1 used APPLIED for an acknowledged raw input with NOT_VERIFIED effect.
        if text("code") != Some("DISPATCHED")
            || !matches!(text("operation_state"), Some("DISPATCHED" | "APPLIED"))
            || text("effect") != Some("NOT_VERIFIED")
            || receipt
                .get("native_ack")
                .and_then(|ack| ack.get("ok"))
                .and_then(JsonValue::as_u64)
                != Some(1)
        {
            return Err(self
                .unconfirmed("MCP did not confirm input dispatch", true)
                .into());
        }
        Ok(())
    }

    fn recording_status(&self, slot: usize, label: &str) -> Option<RecordingStatus> {
        self.recordings
            .get(&slot)
            .map(|(_, recording)| RecordingStatus {
                active: recording.active,
                directory: Some(recording.directory.clone()),
                recording_directory: Some(recording.directory.clone()),
                message: format!("{label} · {}", recording.directory.display()),
            })
    }

    fn active_recording(&self, slot: usize, session: &Session) -> bool {
        self.recordings
            .get(&slot)
            .is_some_and(|(id, recording)| id == &session.id && recording.active)
    }

    fn finish_recording(
        &mut self,
        slot: usize,
        session: &Session,
        reason: &str,
        failure: Option<&str>,
    ) -> Option<RecordingStatus> {
        if !self.active_recording(slot, session) {
            return None;
        }
        let after = if let Some(error) = failure {
            Evidence {
                errors: vec![error.to_owned()],
                ..Evidence::default()
            }
        } else {
            self.collect_evidence(session)
        };
        self.finalize_recording(slot, after, reason)
    }

    fn finalize_recording(
        &mut self,
        slot: usize,
        after: Evidence,
        reason: &str,
    ) -> Option<RecordingStatus> {
        let (_, recording) = self.recordings.get_mut(&slot)?;
        let label = match recording.finish(after, reason) {
            Ok(()) if reason == "STOPPED" => "Stopped".into(),
            Ok(()) => format!("Stopped ({reason})"),
            Err(error) => format!("Recording error: {error}"),
        };
        self.recording_status(slot, &label)
    }

    fn record(
        &mut self,
        slot: usize,
        session: Option<&Session>,
        command: RecordingCommand,
    ) -> Result<Reply, String> {
        if let RecordingCommand::Export {
            directory,
            description,
            options,
        } = command
        {
            let (_, recording) = self
                .recordings
                .get(&slot)
                .filter(|(app_id, recording)| {
                    recording.directory == directory
                        && session.is_none_or(|session| &session.id == app_id)
                })
                .ok_or("Select the recording to prepare")?;
            let path = recording.export(&description, options)?;
            let package = recording::prepare_handoff(&path)?;
            let status = RecordingStatus {
                active: false,
                directory: Some(path.clone()),
                recording_directory: Some(directory),
                message: format!("READY · {}", path.display()),
            };
            return Ok(Reply::Prepared { status, package });
        }
        let session = session.ok_or("Connect a guest app first")?;
        let active = self.active_recording(slot, session);
        let status: Result<RecordingStatus, String> = match command {
            RecordingCommand::Start => {
                if !session.input_allowed || active {
                    return Err("Recording requires a connected view with Human View input".into());
                }
                recording::check_recording_headroom(&self.recording_root, 0)?;
                let before = self.collect_evidence(session);
                if before.png.is_none() && before.tree.is_none() {
                    return Err(format!(
                        "Recording unavailable: {}",
                        before.errors.join(", ")
                    ));
                }
                let recording = Recording::start(
                    &self.recording_root,
                    &session.id,
                    session.pid,
                    session.window,
                    before,
                )?;
                self.recordings
                    .insert(slot, (session.id.clone(), recording));
                self.recording_status(slot, "Recording")
                    .ok_or_else(|| "Recording unavailable".into())
            }
            RecordingCommand::Stop => self
                .finish_recording(slot, session, "STOPPED", None)
                .ok_or_else(|| "No active recording".into()),
            RecordingCommand::Screenshot => {
                let directory = if active {
                    &self
                        .recordings
                        .get(&slot)
                        .expect("active recording")
                        .1
                        .directory
                } else {
                    &self.recording_root
                };
                recording::check_recording_headroom(directory, 0)?;
                let png = self.capture_png(session)?;
                let path = if active {
                    self.recordings
                        .get_mut(&slot)
                        .expect("active recording")
                        .1
                        .screenshot(&png)?
                } else {
                    recording::screenshot(
                        &self.recording_root,
                        &session.id,
                        session.pid,
                        session.window,
                        &png,
                    )?
                };
                Ok(RecordingStatus {
                    active,
                    directory: path.parent().map(Path::to_path_buf),
                    recording_directory: if active {
                        path.parent().map(Path::to_path_buf)
                    } else {
                        None
                    },
                    message: format!("Screenshot · {}", path.display()),
                })
            }
            RecordingCommand::Export { .. } => unreachable!(),
        };
        Ok(Reply::Recording(Ok(status?)))
    }

    fn collect_evidence(&mut self, session: &Session) -> Evidence {
        let mut evidence = Evidence::default();
        match self.capture_png(session) {
            Ok(png) => evidence.png = Some(png),
            Err(error) => evidence.errors.push(format!("PNG: {error}")),
        }
        match self.guest_tree(session) {
            Ok(tree) => evidence.tree = Some(tree.serialize_json()),
            Err(error) => evidence.errors.push(format!("UI tree: {error}")),
        }
        evidence
    }

    fn capture_png(&mut self, session: &Session) -> Result<Vec<u8>, String> {
        let id = session.id.serialize_json();
        let window = session.window;
        let (option, limit) = if self.retained_grab_metadata_only {
            (r#","metadata_only":true"#, MAX_REPLY_BYTES)
        } else {
            ("", MAX_INLINE_GRAB_REPLY_BYTES)
        };
        let result = self
            .call_tool_with_limit(
                "mss_grab",
                &format!(r#"{{"app_id":{id},"w":{window}{option}}}"#),
                None,
                limit,
            )
            .map_err(ToolCallError::message)?;
        if self.retained_grab_metadata_only && result.get("sha256").is_none() {
            return Err("MSS metadata-only retained capture reply lacks its PNG digest".into());
        }
        Self::load_screenshot(session, &result)
    }

    fn load_screenshot(session: &Session, result: &JsonValue) -> Result<Vec<u8>, String> {
        let pixels = frame_pixels(result)?;
        // Older retained-grab replies place the digest only in the receipt.
        let reported_hash = result
            .get("sha256")
            .map(|value| value.as_str().ok_or("Invalid PNG reply digest"))
            .transpose()?;
        let (png, _) = verified_frame_png(session, result, pixels, reported_hash)?;
        decode_verified_frame(&png, pixels)?;
        Ok(png)
    }
    fn guest_tree(&mut self, session: &Session) -> Result<JsonValue, String> {
        let response = self.tool("mss_ui_tree", &app_argument(&session.id))?;
        let tree = select_semantic_window(&response, session.window)?;
        Ok(object([("trees", JsonValue::Array(vec![tree.clone()]))]))
    }

    fn input_with_recording(
        &mut self,
        slot: usize,
        session: &Session,
        geometry: InputGeometry,
        frame_sequence: FrameSequence,
        event: Input,
    ) -> Reply {
        let active = self.active_recording(slot, session);
        let motion = matches!(event, Input::Move { .. });
        let before = if active && !motion {
            self.guest_tree(session).ok()
        } else {
            None
        };
        let (tool, args, kind) = input_args(&event);
        let requested_at = SystemTime::now().duration_since(UNIX_EPOCH).ok();
        let result = self.input(session, geometry, frame_sequence, tool, &args);
        let control_lost = !session.owner && matches!(&result, Err(ToolCallError::ControlLost(_)));
        let result = result.map_err(ToolCallError::message);
        let mut recording_status = None;
        if active {
            let after = if !motion && result.is_ok() {
                self.guest_tree(session).ok()
            } else {
                None
            };
            let observation = observation(&event, before.as_ref(), after.as_ref());
            let outcome = result
                .as_ref()
                .err()
                .map(String::as_str)
                .unwrap_or("REMOTE_ACKNOWLEDGED");
            let mut entry = JsonValue::deserialize_json_strict(&format!("{{{args}}}"))
                .unwrap_or_else(|_| object([]));
            if let Some(fields) = entry.as_object_mut() {
                fields.insert("kind".into(), JsonValue::String(kind.into()));
                if let Some(time) = requested_at {
                    fields.insert(
                        "dispatch_utc_unix_ms".into(),
                        JsonValue::U64(time.as_millis() as u64),
                    );
                }
                if let Some(text) = fields.remove("t") {
                    fields.insert("text".into(), text);
                }
                let phases: &[_] = match kind {
                    "click" => &["mouse_down", "mouse_up"],
                    "drag" => &["mouse_down", "move", "mouse_up"],
                    "key" => &["key_down", "key_up"],
                    _ => &[],
                };
                if !phases.is_empty() {
                    fields.insert(
                        "phases".into(),
                        JsonValue::Array(
                            phases
                                .iter()
                                .map(|phase| JsonValue::String((*phase).into()))
                                .collect(),
                        ),
                    );
                }
            }
            let (_, recording) = self.recordings.get_mut(&slot).expect("active recording");
            if let Err(error) = recording.action(entry, outcome, observation) {
                recording_status = self
                    .finish_recording(slot, session, "WRITE_FAILED", Some(&error))
                    .or_else(|| self.recording_status(slot, &format!("Recording error: {error}")));
            } else if let Err(error) = &result
                && remote_unavailable(error)
            {
                recording_status =
                    self.finish_recording(slot, session, "REMOTE_UNAVAILABLE", Some(error));
            }
        }
        match (control_lost, result) {
            (true, Err(error)) => Reply::InputControlLost {
                session: session.clone(),
                error,
                recording: recording_status,
            },
            (_, result) => Reply::Input {
                result,
                recording: recording_status,
            },
        }
    }

    fn resize(&mut self, session: &Session, size: [u32; 2]) -> Result<Reply, String> {
        let [width, height] = size;
        let id = session.id.serialize_json();
        let window = session.window;
        let status = self.tool("mss_status", &app_argument(&session.id))?;
        if let Err(error) = check_mutation_status(&status, session.pid) {
            return match error {
                MutationStatusError::PriorOutcomeUnknown => Ok(Reply::ResizeReadbackUnavailable {
                    session: session.clone(),
                    error: error.message().into(),
                    recording: None,
                }),
                MutationStatusError::ProcessChanged => Err(error.message().into()),
            };
        }
        bound_window(&status, window)?;
        let result = self.call_tool(
            "mss_resize",
            &format!(
                r#"{{"app_id":{id},"w":{window},"width":{width},"height":{height},"preview":true}}"#
            ),
            None,
        );
        match result {
            Err(ToolCallError::ResizeStorageRefused(code)) => Ok(Reply::ResizeStorageRefused {
                session: session.clone(),
                requested: size,
                code,
            }),
            Err(ToolCallError::ControlLost(_)) if !session.owner => {
                // Stay attached. The scheduler will verify fresh pixels with a read-only preview.
                Ok(Reply::PreviewDowngraded {
                    frame: None,
                    resize_allowed: false,
                    verified_resize: false,
                    recording: None,
                })
            }
            Err(error) => Err(error.message()),
            Ok(result) => {
                let dispatched = result.get("code").and_then(JsonValue::as_str) == Some("RESIZED");
                let loaded = Self::load_resize(session, &result, size).map_err(|error| {
                    if dispatched && !is_outcome_unknown(&error) {
                        format!("MSS · OUTCOME_UNKNOWN · Resize verification failed · {error}")
                    } else {
                        error
                    }
                })?;
                // A verified resize captures while its exact FIFO ticket is running.
                let sequence = FrameSequence::from_reply(
                    self.frame_sequence_supported,
                    result.get("operation_sequence"),
                    1,
                );
                Ok(Self::bind_frame_sequence(loaded, sequence))
            }
        }
    }

    fn bind_frame_sequence(mut reply: Reply, sequence: FrameSequence) -> Reply {
        match &mut reply {
            Reply::Frame(frame, _)
            | Reply::PreviewDowngraded {
                frame: Some((frame, _)),
                ..
            } => frame.sequence = sequence,
            Reply::PreviewUnchanged {
                sequence: binding, ..
            } => *binding = sequence,
            _ => {}
        }
        reply
    }

    fn load_resize(
        session: &Session,
        result: &JsonValue,
        requested: [u32; 2],
    ) -> Result<Reply, String> {
        let code = result.get("code").and_then(JsonValue::as_str);
        if !matches!(code, Some("RESIZED" | "UNCHANGED"))
            || result.get("effect").and_then(JsonValue::as_str) != Some("VERIFIED")
            || result.get("operation_state").and_then(JsonValue::as_str) != Some("APPLIED")
        {
            return Err(
                "MSS · OUTCOME_UNKNOWN · resize reply did not confirm a verified operation".into(),
            );
        }
        if let Some(acknowledgement) = result.get("native_ack") {
            let consistent = if code == Some("RESIZED") {
                pair(acknowledgement, "resize", JsonValue::as_f64) == Some(requested.map(f64::from))
            } else {
                acknowledgement == &JsonValue::Null
            };
            if !consistent {
                return Err(
                    "MSS · OUTCOME_UNKNOWN · Native resize acknowledgement contradicts the resize result"
                        .into(),
                );
            }
        }
        let layout = pair(result, "layout_size", JsonValue::as_f64)
            .filter(|size: &[f64; 2]| size.iter().all(|axis| axis.is_finite() && *axis > 0.0))
            .ok_or("MSS · STALE_GEOMETRY · resize frame has no valid layout size")?;
        let dpi = result
            .get("dpi")
            .and_then(JsonValue::as_f64)
            .filter(|dpi| dpi.is_finite() && *dpi > 0.0)
            .ok_or("MSS · STALE_GEOMETRY · resize frame has no valid DPI")?;
        let status = result
            .get("status")
            .ok_or("MSS · STALE_GEOMETRY · resize frame has no observed window status")?;
        if status.get("pid").and_then(JsonValue::as_u64) != Some(session.pid) {
            return Err("MSS · WINDOW_UNVERIFIED · resize status process identity changed".into());
        }
        let geometry = ResizeGeometry {
            requested,
            layout,
            dpi,
        };
        let observed = bound_window(status, session.window)?;
        let pixels = frame_pixels(result)?;
        if !(InputGeometry {
            resize: geometry,
            pixels,
        })
        .matches(observed)
        {
            return Err(
                "MSS · STALE_GEOMETRY · resize frame disagrees with observed window geometry"
                    .into(),
            );
        }
        // Match the router's physical-pixel rounding and three-decimal point reporting.
        let tolerance = 0.5 / dpi + 0.001;
        if layout
            .into_iter()
            .zip(requested)
            .any(|(actual, wanted)| (actual - f64::from(wanted)).abs() > tolerance)
        {
            return Err(
                "MSS · STALE_GEOMETRY · observed layout differs from the requested resize".into(),
            );
        }
        let reported_hash = frame_reply_digest(session, result)?;
        let (png, sha256) = verified_frame_png(session, result, pixels, Some(reported_hash))?;
        let image = match decode_frame(&png, pixels) {
            Ok(image) => image,
            Err(FrameDecodeError::Decoder(error)) if code == Some("RESIZED") => {
                return Ok(Reply::ResizeReadbackUnavailable {
                    session: session.clone(),
                    error: format!("MSS · OUTCOME_UNKNOWN · Resize verification failed · {error}"),
                    recording: None,
                });
            }
            Err(error) => return Err(error.message()),
        };
        let mut frame = Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(geometry),
            pixels,
            sha256,
        };
        if let Some(resize_allowed) = Self::preview_downgrade(session, result) {
            if !resize_allowed {
                frame.resize = None;
            }
            return Ok(Reply::PreviewDowngraded {
                frame: Some((frame, image)),
                resize_allowed,
                verified_resize: true,
                recording: None,
            });
        }
        Ok(Reply::Frame(frame, image))
    }

    fn preview(
        &mut self,
        session: &Session,
        previous_sha256: Option<&str>,
        previous_resize: Option<(ResizeGeometry, [u32; 2])>,
    ) -> Result<Reply, ToolCallError> {
        let id = session.id.serialize_json();
        let window = session.window;
        let args = if previous_resize.is_some() {
            let binding = if self.frame_sequence_supported {
                r#","frame_binding":true"#
            } else {
                ""
            };
            format!(r#"{{"app_id":{id},"w":{window},"preview":true,"geometry":true{binding}}}"#)
        } else {
            format!(r#"{{"app_id":{id},"w":{window},"preview":true}}"#)
        };
        let result = self.call_tool("mss_grab", &args, None)?;
        let reply = Self::load_preview(session, &result, previous_resize, previous_sha256)?;
        let value = result
            .get("frame_sequence")
            .filter(|_| previous_resize.is_some());
        Ok(Self::bind_frame_sequence(
            reply,
            FrameSequence::from_reply(self.frame_sequence_supported, value, 0),
        ))
    }

    fn load_preview(
        session: &Session,
        result: &JsonValue,
        previous_resize: Option<(ResizeGeometry, [u32; 2])>,
        previous_sha256: Option<&str>,
    ) -> Result<Reply, String> {
        if result.get("pid").and_then(JsonValue::as_u64) != Some(session.pid) {
            return Err("MSS preview process identity changed".into());
        }
        let downgrade = Self::preview_downgrade(session, result);
        let resize = if let Some((geometry, previous_pixels)) = previous_resize {
            let pixels = frame_pixels(result)?;
            let layout = pair(result, "layout_size", JsonValue::as_f64)
                .filter(|size: &[f64; 2]| size.iter().all(|axis| axis.is_finite() && *axis > 0.0))
                .ok_or(STALE_PREVIEW_MAPPING)?;
            let dpi = result
                .get("dpi")
                .and_then(JsonValue::as_f64)
                .filter(|dpi| dpi.is_finite() && *dpi > 0.0)
                .ok_or(STALE_PREVIEW_MAPPING)?;
            if downgrade == Some(false) {
                // An authorized passive frame has no input projection to preserve.
                None
            } else if pixels != previous_pixels || layout != geometry.layout || dpi != geometry.dpi
            {
                if downgrade.is_some() {
                    return Err(STALE_PREVIEW_MAPPING.into());
                }
                // A verified frame may be obsolete for the latest viewport. Return no pixels.
                Self::load_frame(session, result, None, previous_sha256)?;
                return Ok(Reply::PreviewMappingChanged {
                    session: session.clone(),
                    requested: geometry.requested,
                });
            } else {
                Some(geometry)
            }
        } else {
            None
        };
        let frame = Self::load_frame(session, result, resize, previous_sha256)?;
        if let Some(resize_allowed) = downgrade {
            return Ok(Reply::PreviewDowngraded {
                frame,
                resize_allowed,
                verified_resize: false,
                recording: None,
            });
        }
        Ok(match frame {
            Some((frame, image)) => Reply::Frame(frame, image),
            None => Reply::PreviewUnchanged {
                sha256: frame_reply_digest(session, result)?.to_owned(),
                sequence: FrameSequence::Legacy,
            },
        })
    }

    fn preview_downgrade(session: &Session, result: &JsonValue) -> Option<bool> {
        let resize_allowed = session.resize_allowed
            && result.get("human_view_resize") != Some(&JsonValue::Bool(false));
        let input_allowed = session.input_allowed
            && resize_allowed
            && result.get("human_view_control") != Some(&JsonValue::Bool(false));
        (!session.owner
            && (resize_allowed != session.resize_allowed || input_allowed != session.input_allowed))
            .then_some(resize_allowed)
    }

    fn load_frame(
        session: &Session,
        result: &JsonValue,
        resize: Option<ResizeGeometry>,
        previous_sha256: Option<&str>,
    ) -> Result<Option<(Frame, ImageBuffer)>, String> {
        let reported_hash = frame_reply_digest(session, result)?;
        let pixels = frame_pixels(result)?;
        if Some(reported_hash) == previous_sha256 {
            let (file, receipt_hash) = open_frame_png(session, result, Some(reported_hash))?;
            let digest = scan_frame_png(BufReader::new(file.take(MAX_PNG_BYTES + 1)), pixels)?;
            if digest != receipt_hash {
                return Err("PNG bytes do not match the verified digest".into());
            }
            return Ok(None);
        }
        let (png, sha256) = verified_frame_png(session, result, pixels, Some(reported_hash))?;
        let image = decode_verified_frame(&png, pixels)?;
        Ok(Some((
            Frame {
                sequence: FrameSequence::Legacy,
                resize,
                pixels,
                sha256,
            },
            image,
        )))
    }
    fn close_app(
        &mut self,
        id: &str,
        expected_pid: Option<u64>,
        expected_birth: Option<&str>,
    ) -> Result<DisconnectOutcome, String> {
        let result = self.tool(
            "mss_close_app",
            &format!(r#"{{"app_id":{}}}"#, id.serialize_json()),
        )?;
        confirm_app_closed(&result, id, expected_pid, expected_birth)
    }

    fn close_after_failure(self, failure: &str) -> Result<(), String> {
        let cleanup = self.close();
        report_shutdown_error(format_args!("{failure}"));
        if let Err(error) = &cleanup {
            report_shutdown_error(format_args!("{error}"));
        }
        cleanup
    }

    fn close(self) -> Result<(), String> {
        self.close_with_recording_finalizer(|recording, reason| {
            recording.finish(Evidence::default(), reason)
        })
    }

    fn close_with_recording_finalizer(
        mut self,
        finish: impl Fn(&mut Recording, &str) -> Result<(), String> + Sync,
    ) -> Result<(), String> {
        let start = Instant::now();
        let mut observe_router = || {
            self.stdio.stop(start + Duration::from_secs(1));
            confirm_router_exit(
                &mut self.child,
                start + ROUTER_CLOSE_TIMEOUT,
                Some(&mut self.stdio),
            )
        };
        let has_active_recording = self
            .recordings
            .values()
            .any(|(_, recording)| recording.active);

        let reason = if self.failure.is_some() {
            "REMOTE_UNAVAILABLE"
        } else {
            "VIEWER_SHUTDOWN"
        };
        let mut finalize = || {
            let mut failures = 0;
            for (_, recording) in self.recordings.values_mut() {
                let failed = if recording.active {
                    finish(recording, reason).is_err()
                } else {
                    // A lost Stop reply can leave a known incomplete journal.
                    !recording.is_complete()
                };
                failures += usize::from(failed);
            }
            if failures == 0 {
                Ok(())
            } else {
                Err(format!(
                    "MSS · RECORDING_FINALIZATION_FAILED · failed to finish {failures} recording(s)"
                ))
            }
        };

        let (cleanup, recording_cleanup) = if has_active_recording {
            // Final journal sync is local. Keep it independent of the retained Router drain.
            let (cleanup, finalizer) = thread::scope(|scope| {
                let finalizer = thread::Builder::new()
                    .name("mss-recording-finalization".into())
                    .spawn_scoped(scope, &mut finalize);
                let cleanup = observe_router();
                (cleanup, finalizer.map(|worker| worker.join()))
            });
            let result = match finalizer {
                Ok(result) => result.unwrap_or_else(|_| {
                    Err("MSS · RECORDING_FINALIZATION_UNVERIFIED · recording worker stopped".into())
                }),
                // Nothing ran if the thread could not be created.
                Err(_) => finalize(),
            };
            (cleanup, result)
        } else {
            // Only inspect known results when all retained recordings are inactive.
            (observe_router(), finalize())
        };
        match (cleanup, recording_cleanup) {
            (Ok(()), result) | (result, Ok(())) => result,
            (Err(error), Err(recording_error)) => Err(format!("{error} · {recording_error}")),
        }
    }
}

fn app_birth_utc(record: &JsonValue) -> Option<&str> {
    record
        .get("app_birth_utc")
        .and_then(JsonValue::as_str)
        .filter(|birth| !birth.trim().is_empty())
}

fn matches_process_birth(record: &JsonValue, expected_birth: Option<&str>) -> bool {
    // Both records carry the exact launcher timestamp, including its fractional ticks.
    expected_birth.is_none_or(|expected| app_birth_utc(record) == Some(expected))
}

fn confirm_app_closed(
    result: &JsonValue,
    id: &str,
    expected_pid: Option<u64>,
    expected_birth: Option<&str>,
) -> Result<DisconnectOutcome, String> {
    if result.get("app_id").and_then(JsonValue::as_str) != Some(id)
        || expected_pid
            .is_some_and(|pid| result.get("pid").and_then(JsonValue::as_u64) != Some(pid))
    {
        return Err(
            "MSS · OUTCOME_UNKNOWN · close result does not identify the selected app".into(),
        );
    }
    match result.get("state").and_then(JsonValue::as_str) {
        Some("CLOSED" | "FAILED_CLOSED") if !matches_process_birth(result, expected_birth) => Err(
            "MSS · OUTCOME_UNKNOWN · Close receipt does not match the selected process birth"
                .into(),
        ),
        Some("CLOSED") => Ok(DisconnectOutcome::Closed),
        Some("FAILED_CLOSED") => Ok(DisconnectOutcome::FailedClosed),
        Some("CLEANUP_PENDING") => Err("MSS · CLEANUP_PENDING".into()),
        _ => Err("MSS · OUTCOME_UNKNOWN · MSS did not confirm the app exit".into()),
    }
}

#[cfg(test)]
mod app_close_tests {
    use super::*;

    #[test]
    fn close_reply_refuses_a_different_app_id() {
        let result = object([
            ("app_id", "app_different".into()),
            ("pid", 42_u64.into()),
            ("state", "CLOSED".into()),
        ]);
        let error = confirm_app_closed(&result, "app_selected", Some(42), None).unwrap_err();
        assert!(error.contains("OUTCOME_UNKNOWN"));
    }

    #[test]
    fn close_reply_requires_the_known_pid_without_changing_terminal_status_handling() {
        let id = "app_selected";
        let result = |pid: u64, state: &str| {
            object([
                ("app_id", id.into()),
                ("pid", pid.into()),
                ("state", state.into()),
            ])
        };
        assert!(confirm_app_closed(&result(42, "CLOSED"), id, Some(42), None).is_ok());
        assert!(
            confirm_app_closed(&result(43, "CLOSED"), id, Some(42), None)
                .unwrap_err()
                .contains("OUTCOME_UNKNOWN")
        );
        assert_eq!(
            confirm_app_closed(&result(42, "FAILED_CLOSED"), id, Some(42), None),
            Ok(DisconnectOutcome::FailedClosed)
        );
        assert_eq!(
            confirm_app_closed(&result(42, "CLEANUP_PENDING"), id, Some(42), None),
            Err("MSS · CLEANUP_PENDING".into())
        );
        assert!(is_outcome_unknown(
            &confirm_app_closed(&result(42, "OTHER"), id, Some(42), None).unwrap_err()
        ));

        let missing_pid = object([("app_id", id.into()), ("state", "CLOSED".into())]);
        assert!(confirm_app_closed(&missing_pid, id, Some(42), None).is_err());
        assert!(confirm_app_closed(&missing_pid, id, None, None).is_ok());
        let missing_id = object([("pid", 42_u64.into()), ("state", "CLOSED".into())]);
        assert!(confirm_app_closed(&missing_id, id, None, None).is_err());
    }
}

fn open_router_stdio(
    child: &mut Child,
    close_timeout: Duration,
    open: impl FnOnce(
        std::process::ChildStdin,
        std::process::ChildStdout,
        &mut PipeCancellation,
    ) -> io::Result<Stdio>,
) -> Result<Stdio, String> {
    let input = child.stdin.take().expect("spawn requested piped stdin");
    let output = child.stdout.take().expect("spawn requested piped stdout");
    let (error, output) = match PipeCancellation::for_child(&input, &output) {
        Ok(mut cancellation) => match open(input, output, &mut cancellation) {
            Ok(stdio) => return Ok(stdio),
            Err(error) => {
                // The failed worker start released the original pipes. Release the duplicate
                // writer for EOF and keep the reader during bounded exit observation.
                cancellation.close_stdin();
                (error, cancellation.take_stdout())
            }
        },
        Err(error) => {
            drop(input);
            (error, Some(output))
        }
    };
    let setup = format!("MSS MCP pipe setup: {error}");
    match confirm_router_exit_with_output(child, Instant::now() + close_timeout, None, output) {
        Ok(()) => Err(setup),
        Err(cleanup) => Err(format!("{setup}; {cleanup}")),
    }
}

fn confirm_router_exit(
    child: &mut Child,
    deadline: Instant,
    stdio: Option<&mut Stdio>,
) -> Result<(), String> {
    confirm_router_exit_with_output(child, deadline, stdio, None)
}

fn confirm_router_exit_with_output(
    child: &mut Child,
    deadline: Instant,
    mut stdio: Option<&mut Stdio>,
    mut stdout: Option<std::process::ChildStdout>,
) -> Result<(), String> {
    let mut router_status = None;
    let mut router_check_error = None;
    let mut drain_error = None;
    let mut worker_failed = false;
    while Instant::now() < deadline {
        if router_status.is_none() {
            match child.try_wait() {
                Ok(status) => router_status = status,
                Err(error) => {
                    router_check_error.get_or_insert(error);
                }
            }
        }
        if let Some(pipes) = stdio.as_deref_mut()
            && let Some(joined) = pipes.poll_stop()
        {
            worker_failed = !joined;
            // A failed join also releases the worker's pipe ownership.
            stdout = pipes.router_output_after_stop();
            stdio = None;
        }
        if router_status.is_some() && stdio.is_none() {
            break;
        }

        if let Some(output) = stdout.as_mut() {
            match drain_ready_router_output(output) {
                // Output discarded during cleanup never becomes an RPC result.
                Ok(true) => continue,
                Ok(false) => {}
                Err(error) if error.kind() == io::ErrorKind::BrokenPipe => stdout = None,
                Err(error) => {
                    // Record the diagnostic after the independent child observation.
                    drain_error = Some(error);
                    stdout = None;
                }
            }
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        thread::sleep(remaining.min(POLL_INTERVAL));
    }

    let mut problems = Vec::new();
    if let Some(error) = router_check_error {
        problems.push(format!("router exit check: {error}"));
    }
    match router_status {
        Some(status) if !status.success() => problems.push(format!("router exited: {status}")),
        None => problems.push("router exit was not confirmed".into()),
        _ => {}
    }
    if worker_failed {
        problems.push("Desktop pipe worker failed".into());
    }
    if stdio.is_some() {
        problems.push("Desktop pipe exit was not confirmed".into());
    }
    let cleanup = if problems.is_empty() {
        Ok(())
    } else {
        Err(format!("MSS · CLEANUP_PENDING · {}", problems.join(" · ")))
    };
    if let Some(error) = drain_error {
        report_shutdown_error(format_args!("MSS · router output drain: {error}"));
    }
    cleanup
}

#[cfg(windows)]
fn drain_ready_router_output(stdout: &mut std::process::ChildStdout) -> io::Result<bool> {
    use std::os::windows::io::{AsRawHandle, RawHandle};

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn PeekNamedPipe(
            pipe: RawHandle,
            buffer: *mut std::ffi::c_void,
            buffer_size: u32,
            bytes_read: *mut u32,
            available: *mut u32,
            bytes_left: *mut u32,
        ) -> i32;
    }

    // This is the private, overlapped std pipe after its only other reader has
    // joined. Its available bytes cannot be consumed by a separate reader.
    let mut available = 0_u32;
    if unsafe {
        PeekNamedPipe(
            stdout.as_raw_handle(),
            std::ptr::null_mut(),
            0,
            std::ptr::null_mut(),
            &mut available,
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    if available == 0 {
        return Ok(false);
    }
    let mut discard = [0_u8; 8192];
    let count = (available as usize).min(discard.len());
    stdout.read(&mut discard[..count]).map(|read| read != 0)
}

#[cfg(not(windows))]
fn drain_ready_router_output(_: &mut std::process::ChildStdout) -> io::Result<bool> {
    Ok(false)
}

fn remote_unavailable(error: &str) -> bool {
    [
        "TRANSPORT_LOST",
        "REMOTE_UNAVAILABLE",
        "OUTCOME_UNKNOWN",
        "APP_UNAVAILABLE",
        "IDENTITY_UNVERIFIED",
        "WINDOW_UNVERIFIED",
        "MSS MCP",
    ]
    .iter()
    .any(|code| error.contains(code))
}

fn object<const N: usize>(fields: [(&str, JsonValue); N]) -> JsonValue {
    JsonValue::Object(
        fields
            .into_iter()
            .map(|(key, value)| (key.into(), value))
            .collect(),
    )
}

fn semantic_window_key(window: &JsonValue) -> Option<(&str, u64)> {
    let key = window.get("window")?.as_str()?;
    let (session, slot) = key.split_once(':')?;
    let session = session.parse::<u32>().ok()?;
    let slot = slot.parse::<u32>().ok()?;
    (key == format!("{session}:{slot}")).then_some((key, u64::from(slot)))
}

fn select_semantic_window(tree: &JsonValue, slot: u64) -> Result<&JsonValue, String> {
    let windows = tree
        .get("trees")
        .and_then(JsonValue::as_array)
        .ok_or("No guest semantic tree")?;
    let mut matches = windows
        .iter()
        .filter(|window| semantic_window_key(window).is_some_and(|(_, index)| index == slot));
    matches
        .next()
        .filter(|_| matches.next().is_none())
        .ok_or_else(|| "No unique guest semantic window".into())
}

fn tree_window(tree: &JsonValue) -> Option<&JsonValue> {
    let [window] = tree.get("trees")?.as_array()?.as_slice() else {
        return None;
    };
    Some(window)
}

fn focused(window: &JsonValue) -> Option<&JsonValue> {
    let id = window.get("focus")?.as_str()?;
    window
        .get("nodes")?
        .as_array()?
        .iter()
        .find(|node| node.get("id").and_then(JsonValue::as_str) == Some(id))
}

fn semantic_fields(node: &JsonValue) -> JsonValue {
    let keys = [
        "id",
        "role",
        "path",
        "state",
        "value",
        "text",
        "selection",
        "name",
    ];
    JsonValue::Object(
        keys.into_iter()
            .filter_map(|key| Some((key.into(), node.get(key)?.clone())))
            .collect(),
    )
}

fn observation(
    event: &Input,
    before: Option<&JsonValue>,
    after: Option<&JsonValue>,
) -> Option<JsonValue> {
    let after = tree_window(after?)?;
    let (key, _) = semantic_window_key(after)?;
    let before = if let Some(tree) = before {
        let window = tree_window(tree)?;
        if semantic_window_key(window)?.0 != key {
            return None;
        }
        Some(window)
    } else {
        None
    };
    let node = focused(after)?;
    let id = node.get("id")?.as_str()?;
    if let Input::Click { point, .. } | Input::Drag { end: point, .. } = event {
        let [x, y, width, height] = node.get("bounds")?.as_array()?.as_slice() else {
            return None;
        };
        let (x, y, width, height) = (x.as_f64()?, y.as_f64()?, width.as_f64()?, height.as_f64()?);
        if !(x..x + width).contains(&point.x) || !(y..y + height).contains(&point.y) {
            return None;
        }
    } else if !matches!(event, Input::Text(_) | Input::Key { .. }) {
        return None;
    }
    let previous = before.and_then(|window| {
        window
            .get("nodes")?
            .as_array()?
            .iter()
            .find(|node| node.get("id").and_then(JsonValue::as_str) == Some(id))
    });
    let old = previous.map(semantic_fields);
    let new = semantic_fields(node);
    let verified_change = old.as_ref().is_some_and(|previous| previous != &new);
    Some(object([
        ("binding", JsonValue::String("GUEST_FOCUS_OBSERVED".into())),
        ("before", old.unwrap_or(JsonValue::Null)),
        ("after", new),
        ("observed_change", JsonValue::Bool(verified_change)),
    ]))
}

fn input_args(event: &Input) -> (&'static str, String, &'static str) {
    let point_args = |point: DVec2| format!(r#""x":{},"y":{}"#, point.x, point.y);
    match event {
        Input::Move { point, modifiers } => (
            "mss_ui_mouse",
            format!(
                r#""k":"move",{},{}"#,
                point_args(*point),
                modifier_args(*modifiers)
            ),
            "move",
        ),
        Input::Click {
            point,
            button,
            modifiers,
        } => (
            "mss_ui_mouse",
            format!(
                r#""k":"click",{},"b":{button},{}"#,
                point_args(*point),
                modifier_args(*modifiers)
            ),
            "click",
        ),
        Input::Drag {
            start,
            end,
            button,
            modifiers,
        } => (
            "mss_ui_mouse",
            format!(
                r#""k":"drag",{},"x1":{},"y1":{},"b":{button},{}"#,
                point_args(*start),
                end.x,
                end.y,
                modifier_args(*modifiers)
            ),
            "drag",
        ),
        Input::Scroll {
            point,
            delta,
            modifiers,
        } => (
            "mss_ui_mouse",
            format!(
                r#""k":"scroll",{},"dx":{},"dy":{},{}"#,
                point_args(*point),
                delta.x,
                delta.y,
                modifier_args(*modifiers)
            ),
            "scroll",
        ),
        Input::Key { code, modifiers } => (
            "mss_ui_key",
            format!(r#""c":"{code}","k":"press",{}"#, modifier_args(*modifiers)),
            "key",
        ),
        Input::Text(text) => (
            "mss_ui_key",
            format!(r#""t":{}"#, text.serialize_json()),
            "text",
        ),
    }
}

fn modifier_args(modifiers: KeyModifiers) -> String {
    let KeyModifiers {
        control,
        shift,
        alt,
        ..
    } = modifiers;
    format!(r#""ctrl":{control},"shift":{shift},"alt":{alt}"#)
}

fn valid_app_id(id: &str) -> bool {
    id.strip_prefix("app_").is_some_and(|suffix| {
        suffix.len() == 32 && suffix.bytes().all(|byte| byte.is_ascii_hexdigit())
    })
}

fn app_argument(id: &str) -> String {
    format!(r#"{{"app_id":{}}}"#, id.serialize_json())
}

#[cfg(test)]
mod saved_file_tests {
    use super::*;

    #[test]
    fn folder_list_keeps_closed_apps_and_refuses_duplicate_identity() {
        let id = "app_00000000000000000000000000000001";
        let folder = format!(r#"{{"app_id":"{id}","profile":"rudraoffice","state":"CLOSED"}}"#);
        let response =
            JsonValue::deserialize_json(&format!(r#"{{"folders":[{folder}]}}"#)).unwrap();
        let result = parse_save_folders(&response).unwrap();
        assert_eq!(result[0].app_id, id);
        assert_eq!(result[0].state, "CLOSED");
        let duplicate =
            JsonValue::deserialize_json(&format!(r#"{{"folders":[{folder},{folder}]}}"#)).unwrap();
        assert!(parse_save_folders(&duplicate).is_err());
    }

    #[test]
    fn explorer_save_receipt_requires_the_exact_frozen_document_and_verified_effect() {
        let json = |body: &str| JsonValue::deserialize_json_strict(body).unwrap();
        let session = owned_session_fixture();
        let state = json(&format!(
            r#"{{"app_id":"{}","document_id":"7","revision":"11","is_new":true,"draft_pending":false}}"#,
            session.id
        ));
        let target = parse_document_target(session.clone(), &state).unwrap();
        let choice = SaveSelection {
            target,
            filename: "example.docx".into(),
        };
        let value = json(&format!(
            r#"{{"app_id":"{}","document_id":"7","revision":"11","filename":"example.docx","size_bytes":456,"code":"SAVED","effect":"VERIFIED","operation_state":"APPLIED","operation_id":"op_11111111111111111111111111111111","operation_sequence":4,"sha256":"{}"}}"#,
            session.id,
            "a".repeat(64)
        ));
        assert_eq!(confirmed_explorer_save(&choice, &value), Some(456));
        for (key, replacement) in [
            ("app_id", "app_neighbour"),
            ("revision", "12"),
            ("document_id", "8"),
            ("effect", "NOT_VERIFIED"),
            ("operation_state", "DISPATCHED"),
            ("filename", "elsewhere.docx"),
            ("sha256", ""),
        ] {
            let mut invalid = value.clone();
            invalid
                .as_object_mut()
                .unwrap()
                .insert(key.into(), replacement.into());
            assert!(
                confirmed_explorer_save(&choice, &invalid).is_none(),
                "{key}"
            );
        }
        let mut draft = state;
        draft
            .as_object_mut()
            .unwrap()
            .insert("draft_pending".into(), JsonValue::Bool(true));
        assert!(parse_document_target(session, &draft).is_err());
    }
    #[test]
    fn saved_file_list_checks_application_and_rejects_unsafe_rows() {
        let json = |text| JsonValue::deserialize_json(text).unwrap();
        let files =
            json(r#"{"app_id":"app_a","files":[{"filename":"Проверка.docx","size_bytes":42}]}"#);
        assert_eq!(
            parse_saved_files("app_a", &files).unwrap(),
            [SavedFile {
                filename: "Проверка.docx".into(),
                size_bytes: 42,
            }]
        );
        assert!(parse_saved_files("app_b", &files).is_err());
        for response in [
            r#"{"app_id":"app_a","files":[{"filename":"../outside.docx","size_bytes":42}]}"#,
            r#"{"app_id":"app_a","files":[{"filename":"workbook.xlsx:private","size_bytes":42}]}"#,
            r#"{"app_id":"app_a","files":[{"filename":"report.docx","size_bytes":-1}]}"#,
        ] {
            assert!(parse_saved_files("app_a", &json(response)).is_err());
        }
    }
}

fn parse_document_target(session: Session, reply: &JsonValue) -> Result<DocumentTarget, String> {
    let get = |key| reply.get(key).and_then(JsonValue::as_str);
    let decimal = |key| {
        get(key).filter(|value| {
            value
                .parse::<u64>()
                .is_ok_and(|parsed| *value == parsed.to_string())
        })
    };
    if get("app_id") != Some(session.id.as_str())
        || reply.get("is_new") != Some(&JsonValue::Bool(true))
        || reply.get("draft_pending") != Some(&JsonValue::Bool(false))
    {
        return Err("Select a new Writer document with applied edits before saving".into());
    }
    Ok(DocumentTarget {
        document_id: decimal("document_id")
            .ok_or("Writer returned no verified document ID")?
            .into(),
        revision: decimal("revision")
            .ok_or("Writer returned no verified document revision")?
            .into(),
        session,
    })
}

fn confirmed_explorer_save(choice: &SaveSelection, reply: &JsonValue) -> Option<u64> {
    let get = |key| reply.get(key).and_then(JsonValue::as_str);
    let checksum = get("sha256")?;
    if get("app_id") != Some(choice.target.session.id.as_str())
        || get("document_id") != Some(choice.target.document_id.as_str())
        || get("revision") != Some(choice.target.revision.as_str())
        || get("filename") != Some(choice.filename.as_str())
        || get("code") != Some("SAVED")
        || get("operation_state") != Some("APPLIED")
        || get("effect") != Some("VERIFIED")
        || !confirmed_operation_identity(reply)
        || checksum.len() != 64
        || !checksum.bytes().all(|byte| byte.is_ascii_hexdigit())
    {
        return None;
    }
    reply
        .get("size_bytes")
        .and_then(JsonValue::as_u64)
        .filter(|size| (1..=16 * 1024 * 1024).contains(size))
}

fn parse_save_folders(reply: &JsonValue) -> Result<Vec<SaveFolder>, String> {
    let rows = reply
        .get("folders")
        .and_then(JsonValue::as_array)
        .filter(|rows| rows.len() <= 256)
        .ok_or("MSS returned an invalid save folder list.")?;
    let mut folders = Vec::with_capacity(rows.len());
    for row in rows {
        let app_id = row
            .get("app_id")
            .and_then(JsonValue::as_str)
            .filter(|id| valid_app_id(id))
            .ok_or("MSS returned an invalid save folder App ID.")?;
        if folders
            .iter()
            .any(|folder: &SaveFolder| folder.app_id == app_id)
        {
            return Err("MSS returned duplicate save folders.".into());
        }
        let label = |field| {
            row.get(field)
                .and_then(JsonValue::as_str)
                .filter(|label| {
                    !label.is_empty() && label.len() <= 64 && !label.chars().any(char::is_control)
                })
                .map(str::to_owned)
                .ok_or("MSS returned an invalid save folder label.")
        };
        folders.push(SaveFolder {
            app_id: app_id.to_owned(),
            profile: label("profile")?,
            state: label("state")?,
        });
    }
    Ok(folders)
}

fn parse_saved_files(app_id: &str, reply: &JsonValue) -> Result<Vec<SavedFile>, String> {
    if reply.get("app_id").and_then(JsonValue::as_str) != Some(app_id) {
        return Err("MSS saved files belong to a different app.".into());
    }
    let rows = reply
        .get("files")
        .and_then(JsonValue::as_array)
        .filter(|rows| rows.len() <= 256)
        .ok_or("MSS returned an invalid saved-file list.")?;
    rows.iter()
        .map(|row| {
            let filename = row
                .get("filename")
                .and_then(JsonValue::as_str)
                .filter(|name| {
                    !name.is_empty()
                        && name.len() <= 512
                        && !name.ends_with(['.', ' '])
                        && !name.contains(['/', '\\', ':'])
                        && !name.chars().any(char::is_control)
                })
                .ok_or("MSS returned an invalid saved-file name.")?;
            let size_bytes = row
                .get("size_bytes")
                .and_then(JsonValue::as_u64)
                .ok_or("MSS returned an invalid saved-file size.")?;
            Ok(SavedFile {
                filename: filename.to_owned(),
                size_bytes,
            })
        })
        .collect()
}

fn pair<T>(
    value: &JsonValue,
    key: &str,
    parse: impl Fn(&JsonValue) -> Option<T>,
) -> Option<[T; 2]> {
    let [first, second] = value.get(key)?.as_array()?.as_slice() else {
        return None;
    };
    Some([parse(first)?, parse(second)?])
}

fn frame_reply_digest<'a>(session: &Session, result: &'a JsonValue) -> Result<&'a str, String> {
    if result.get("app_id").and_then(JsonValue::as_str) != Some(session.id.as_str()) {
        return Err("MSS frame is not bound to this tab".into());
    }
    result
        .get("sha256")
        .and_then(JsonValue::as_str)
        .ok_or_else(|| "Missing verified PNG digest".into())
}

fn frame_pixels(result: &JsonValue) -> Result<[u32; 2], String> {
    let pixels = pair(result, "sz", |value| u32::try_from(value.as_u64()?).ok())
        .ok_or("Invalid pixel dimensions")?;
    check_frame_pixel_budget(pixels)?;
    Ok(pixels)
}

fn check_frame_pixel_budget(pixels: [u32; 2]) -> Result<(), &'static str> {
    if pixels.contains(&0) {
        return Err("Invalid pixel dimensions");
    }
    if pixels.iter().any(|axis| *axis > MAX_FRAME_AXIS)
        || u64::from(pixels[0]) * u64::from(pixels[1]) > MAX_FRAME_PIXELS
    {
        return Err("MSS capture exceeds the pixel limit");
    }
    Ok(())
}

enum FrameDecodeError {
    Invalid(String),
    Decoder(String),
}

impl FrameDecodeError {
    fn message(self) -> String {
        match self {
            Self::Invalid(error) | Self::Decoder(error) => error,
        }
    }
}

fn decode_frame(png: &[u8], pixels: [u32; 2]) -> Result<ImageBuffer, FrameDecodeError> {
    let chunks = validate_frame_chunks(png, pixels, None).map_err(FrameDecodeError::Invalid)?;
    verify_frame_idat(png, pixels, chunks)
        .map_err(|error| FrameDecodeError::Decoder(format!("PNG decode: {error}")))?;
    let image = ImageBuffer::from_png(png)
        .map_err(|error| FrameDecodeError::Decoder(format!("PNG decode: {error}")))?;
    if image.width != pixels[0] as usize || image.height != pixels[1] as usize {
        return Err(FrameDecodeError::Invalid(
            "Decoded dimensions disagree with the verified frame".into(),
        ));
    }
    Ok(image)
}

// The chunk validator established the color type and image budget before this calculation.
fn frame_scanline_passes(
    png: &[u8],
    pixels: [u32; 2],
) -> impl Iterator<Item = (usize, usize, usize)> {
    const ADAM7: [(usize, usize, usize, usize); 7] = [
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    ];
    let passes = if png[28] == 0 {
        &[(0, 0, 1, 1)][..]
    } else {
        &ADAM7[..]
    };
    let channels = match png[25] {
        0 | 3 => 1,
        2 => 3,
        4 => 2,
        6 => 4,
        _ => unreachable!("admitted PNG color type"),
    };
    let bits_per_pixel = channels * usize::from(png[24]);
    let [width, height] = pixels.map(|axis| axis as usize);
    passes.iter().filter_map(move |&(x, y, dx, dy)| {
        let columns = width.saturating_sub(x).div_ceil(dx);
        let rows = height.saturating_sub(y).div_ceil(dy);
        let stride = 1 + (columns * bits_per_pixel).div_ceil(8);
        (columns > 0 && rows > 0).then_some((columns, rows, stride))
    })
}

fn frame_scanline_extent(png: &[u8], pixels: [u32; 2]) -> usize {
    frame_scanline_passes(png, pixels)
        .map(|(_, rows, stride)| rows * stride)
        .sum()
}

// The chunk range contains only consecutive, CRC-checked IDAT chunks.
fn verify_frame_idat(png: &[u8], pixels: [u32; 2], frame: FrameChunks) -> Result<(), &'static str> {
    let mut chunks = &png[frame.idat];
    let expected = frame_scanline_extent(png, pixels);
    fn payload_size(chunk: &[u8]) -> usize {
        u32::from_be_bytes(chunk[..4].try_into().expect("verified chunk length")) as usize
    }

    let mut joined = Vec::new();
    let first_len = payload_size(chunks);
    let compressed = if first_len + 12 == chunks.len() {
        &chunks[8..8 + first_len]
    } else {
        joined
            .try_reserve_exact(chunks.len())
            .map_err(|_| "PNG compressed buffer is unavailable")?;
        while !chunks.is_empty() {
            let len = payload_size(chunks);
            joined.extend_from_slice(&chunks[8..8 + len]);
            chunks = &chunks[12 + len..];
        }
        joined.as_slice()
    };

    let mut scanlines = Vec::new();
    scanlines
        .try_reserve_exact(expected)
        .map_err(|_| "PNG scanline buffer is unavailable")?;
    scanlines.resize(expected, 0);
    let (_, written) = makepad_fast_inflate::zlib_decompress(compressed, &mut scanlines)
        .map_err(|_| "PNG image data is invalid or exceeds its IHDR dimensions")?;
    if written != expected {
        return Err("PNG image data is shorter than its IHDR dimensions");
    }
    let bit_depth = usize::from(png[24]);
    if png[25] == 3 && frame.palette_entries < 1 << bit_depth {
        verify_indexed_png_samples(
            &mut scanlines,
            frame_scanline_passes(png, pixels),
            bit_depth,
            frame.palette_entries,
        )?;
    }
    Ok(())
}

fn verify_indexed_png_samples(
    mut scanlines: &mut [u8],
    passes: impl Iterator<Item = (usize, usize, usize)>,
    bit_depth: usize,
    palette_entries: usize,
) -> Result<(), &'static str> {
    let sample_mask = (1 << bit_depth) - 1;
    let valid: [bool; 256] = std::array::from_fn(|packed| {
        (0..8)
            .step_by(bit_depth)
            .all(|shift| ((packed >> shift) & sample_mask) < palette_entries)
    });
    for (columns, rows, stride) in passes {
        let (pass, remaining) = scanlines.split_at_mut(rows * stride);
        scanlines = remaining;
        let padding_bits = (8 - columns * bit_depth % 8) % 8;
        let mut previous: &[u8] = &[];
        for row in pass.chunks_exact_mut(stride) {
            let (filter, row) = row.split_at_mut(1);
            match filter[0] {
                0 => {}
                1..=4 => unfilter_indexed_png_row(row, previous, filter[0]),
                _ => return Err("PNG scanline uses an unknown filter"),
            }
            let (&last, complete) = row.split_last().expect("nonempty indexed row");
            // Padding still participates in the next row's filter.
            if !valid[usize::from(last & (u8::MAX << padding_bits))]
                || complete.iter().any(|&packed| !valid[usize::from(packed)])
            {
                return Err("PNG pixel index is outside its palette");
            }
            previous = row;
        }
    }
    Ok(())
}

fn unfilter_indexed_png_row(row: &mut [u8], previous: &[u8], filter: u8) {
    let mut left = 0;
    let mut corner = 0;
    for (column, packed) in row.iter_mut().enumerate() {
        let above = previous.get(column).copied().unwrap_or(0);
        // The filter distance is one byte for indexed PNGs, even with packed samples.
        let predictor = match filter {
            1 => left,
            2 => above,
            3 => ((u16::from(left) + u16::from(above)) / 2) as u8,
            4 => {
                let [a, b, c] = [left, above, corner].map(i16::from);
                let left_distance = (b - c).abs();
                let above_distance = (a - c).abs();
                let corner_distance = (a + b - 2 * c).abs();
                if left_distance <= above_distance && left_distance <= corner_distance {
                    left
                } else if above_distance <= corner_distance {
                    above
                } else {
                    corner
                }
            }
            _ => unreachable!("admitted indexed PNG filter"),
        };
        *packed = packed.wrapping_add(predictor);
        left = *packed;
        corner = above;
    }
}

fn decode_verified_frame(png: &[u8], pixels: [u32; 2]) -> Result<ImageBuffer, String> {
    decode_frame(png, pixels).map_err(FrameDecodeError::message)
}

fn scan_frame_png(input: impl Read, pixels: [u32; 2]) -> Result<String, String> {
    let mut digest = Sha256::new();
    validate_frame_chunks(input, pixels, Some(&mut digest))?;
    Ok(frame_digest(digest.finalise()))
}

// PNG uses the reflected CRC-32 polynomial over the chunk type and payload.
const PNG_CRC_TABLE: [u32; 256] = {
    let mut table = [0; 256];
    let mut index = 0;
    while index < table.len() {
        let mut crc = index as u32;
        let mut bit = 0;
        while bit < 8 {
            crc = if crc & 1 == 0 {
                crc >> 1
            } else {
                (crc >> 1) ^ 0xedb8_8320
            };
            bit += 1;
        }
        table[index] = crc;
        index += 1;
    }
    table
};

fn update_png_crc(mut crc: u32, bytes: &[u8]) -> u32 {
    for &byte in bytes {
        let index = (crc as u8 ^ byte) as usize;
        crc = (crc >> 8) ^ PNG_CRC_TABLE[index];
    }
    crc
}

fn verify_png_checksum(crc: u32, checksum: &[u8]) -> Result<(), &'static str> {
    if (!crc).to_be_bytes() != checksum {
        return Err("PNG chunk checksum does not match");
    }
    Ok(())
}

struct FrameChunks {
    idat: std::ops::Range<usize>,
    palette_entries: usize,
}

fn validate_frame_chunks(
    mut input: impl Read,
    pixels: [u32; 2],
    mut digest: Option<&mut Sha256>,
) -> Result<FrameChunks, String> {
    check_frame_pixel_budget(pixels)?;
    let mut consume = |bytes: &mut [u8]| {
        input
            .read_exact(bytes)
            .map_err(|_| "PNG chunk exceeds the admitted input")?;
        if let Some(digest) = digest.as_deref_mut() {
            digest.update(bytes);
        }
        Ok::<(), &str>(())
    };
    let mut png_header = [0_u8; 33];
    consume(&mut png_header)?;
    if !png_header.starts_with(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
        || png_header[16..20] != pixels[0].to_be_bytes()
        || png_header[20..24] != pixels[1].to_be_bytes()
    {
        return Err("PNG dimensions disagree with the verified frame".into());
    }

    verify_png_checksum(
        update_png_crc(u32::MAX, &png_header[12..29]),
        &png_header[29..],
    )?;

    let bit_depth = png_header[24];
    let color = png_header[25];
    let valid_depth = match color {
        0 => matches!(bit_depth, 1 | 2 | 4 | 8 | 16),
        2 | 4 | 6 => matches!(bit_depth, 8 | 16),
        3 => matches!(bit_depth, 1 | 2 | 4 | 8),
        _ => false,
    };
    if !valid_depth || png_header[26] != 0 || png_header[27] != 0 || png_header[28] > 1 {
        return Err("PNG has unsupported IHDR parameters".into());
    }

    let mut palette_entries = 0;
    let mut seen_transparency = false;
    let mut idat = 0..0;
    let mut previous_idat = false;
    // Count the verified IHDR along with the chunks read below.
    let mut chunks = 1;
    // Bound metadata before the decoder can allocate independently of the frame dimensions.
    let mut text_chunks = 0;
    let mut text_bytes = 0;
    let mut remaining = MAX_PNG_BYTES - png_header.len() as u64;
    let mut scratch = [0_u8; 8 * 1024];
    loop {
        let mut header = [0_u8; 8];
        consume(&mut header)?;
        let length = u32::from_be_bytes(header[..4].try_into().expect("four-byte length")) as u64;
        let chunk_bytes = length + 12;
        if chunk_bytes > remaining {
            return Err("PNG chunk exceeds the admitted input".into());
        }
        remaining -= chunk_bytes;
        chunks += 1;
        if chunks > MAX_PNG_CHUNKS {
            return Err("PNG chunk count exceeds the MSS frame budget".into());
        }
        let kind = &header[4..8];
        if !kind.iter().all(u8::is_ascii_alphabetic) {
            return Err("PNG chunk type must contain four ASCII letters".into());
        }
        match kind {
            b"acTL" | b"fcTL" | b"fdAT" => return Err("Animated PNG is not a guest frame".into()),
            b"iCCP" | b"zTXt" => return Err("Compressed PNG metadata is not admitted".into()),
            b"tEXt" | b"iTXt" => {
                text_chunks += 1;
                text_bytes += length;
                if text_chunks > MAX_PNG_TEXT_CHUNKS || text_bytes > MAX_PNG_TEXT_BYTES {
                    return Err("PNG text metadata exceeds the MSS frame budget".into());
                }
            }
            b"eXIf" => return Err("PNG EXIF metadata is not admitted for guest frames".into()),
            b"IHDR" => return Err("PNG has a second IHDR chunk".into()),
            b"gAMA" if length != 4 => return Err("PNG gAMA must contain four bytes".into()),
            b"PLTE" => {
                let max_entries = if color == 3 { 1_u64 << bit_depth } else { 256 };
                if !matches!(color, 2 | 3 | 6)
                    || palette_entries != 0
                    || seen_transparency
                    || !idat.is_empty()
                    || !(3..=3 * max_entries).contains(&length)
                    || !length.is_multiple_of(3)
                {
                    return Err("PNG palette length, placement or color type is invalid".into());
                }
                palette_entries = length / 3;
            }
            b"tRNS" => {
                let valid_length = match color {
                    0 => length == 2,
                    2 => length == 6,
                    3 => palette_entries > 0 && length <= palette_entries,
                    _ => false,
                };
                if seen_transparency || !idat.is_empty() || !valid_length {
                    return Err(
                        "PNG transparency length, placement or color type is invalid".into(),
                    );
                }
                seen_transparency = true;
            }
            b"IDAT" => {
                if !idat.is_empty() && !previous_idat {
                    return Err("PNG image data chunks must be consecutive".into());
                }
                if color == 3 && palette_entries == 0 {
                    return Err("Indexed PNG image data requires a palette".into());
                }
                let end = (MAX_PNG_BYTES - remaining) as usize;
                if idat.is_empty() {
                    idat.start = end - chunk_bytes as usize;
                }
                idat.end = end;
            }
            b"IEND" if length != 0 => return Err("PNG has an invalid IEND chunk".into()),
            b"IEND" if idat.is_empty() => return Err("PNG has no image data".into()),
            b"IEND" => {}
            // A clear ancillary bit means the decoder must understand the chunk.
            _ if kind[0] & 0x20 == 0 => return Err("PNG has an unknown critical chunk".into()),
            _ => {}
        }
        previous_idat = kind == b"IDAT";
        let mut crc = update_png_crc(u32::MAX, kind);
        let mut itxt_separators = if kind == b"iTXt" { 2 } else { 0 };
        let mut left = length;
        while left > 0 {
            let count = left.min(scratch.len() as u64) as usize;
            let payload = &mut scratch[..count];
            consume(payload)?;
            if itxt_separators > 0 {
                let fields = if left == length {
                    let keyword_end = payload[..payload.len().min(80)]
                        .iter()
                        .position(|&byte| byte == 0)
                        .filter(|&index| index > 0)
                        .ok_or("PNG iTXt has an invalid keyword length")?;
                    let compression = payload
                        .get(keyword_end + 1..keyword_end + 3)
                        .ok_or("PNG iTXt has incomplete compression fields")?;
                    if compression[0] != 0 {
                        return Err(
                            "PNG iTXt compressed text or an invalid compression flag is not admitted"
                                .into(),
                        );
                    }
                    // Begin after the keyword delimiter and the two compression bytes.
                    &payload[keyword_end + 3..]
                } else {
                    &*payload
                };
                itxt_separators -= fields
                    .iter()
                    .filter(|&&byte| byte == 0)
                    .take(itxt_separators)
                    .count();
            }
            crc = update_png_crc(crc, payload);
            left -= count as u64;
        }
        if itxt_separators != 0 {
            return Err("PNG iTXt is missing a field separator".into());
        }
        let mut checksum = [0_u8; 4];
        consume(&mut checksum)?;
        verify_png_checksum(crc, &checksum)?;
        // The pinned decoder compares 16-bit tRNS keys in native byte order.
        // A valid 16-bit tRNS payload is a single two- or six-byte read.
        if kind == b"tRNS"
            && bit_depth == 16
            && scratch[..length as usize]
                .chunks_exact(2)
                .any(|sample| sample[0] != sample[1])
        {
            return Err("PNG 16-bit transparency with unequal sample bytes is unsupported.".into());
        }
        if kind == b"IEND" {
            return match input.read(&mut scratch[..1]) {
                Ok(0) => Ok(FrameChunks {
                    idat,
                    // The palette check admits at most 256 entries.
                    palette_entries: palette_entries as usize,
                }),
                Ok(_) => Err("PNG has an invalid IEND chunk".into()),
                Err(error) => Err(format!("Read frame file: {error}")),
            };
        }
    }
}
fn open_frame_png(
    session: &Session,
    result: &JsonValue,
    reported_hash: Option<&str>,
) -> Result<(fs::File, String), String> {
    let reported_path = result
        .get("png")
        .and_then(JsonValue::as_str)
        .ok_or("Missing PNG path")?;
    let path = Path::new(reported_path);
    if path.extension().and_then(|extension| extension.to_str()) != Some("png") {
        return Err("Invalid PNG path".into());
    }
    let receipt_bytes = read_frame_artifact(
        open_frame_artifact(
            &session.artifacts,
            &path.with_extension("json"),
            MAX_REPLY_BYTES,
        )?,
        MAX_REPLY_BYTES,
    )?;
    let receipt = parse_reply(&receipt_bytes).map_err(|_| "Invalid PNG receipt")?;
    if receipt.get("pid").and_then(JsonValue::as_u64) != Some(session.pid)
        || receipt.get("app_id").and_then(JsonValue::as_str) != Some(session.id.as_str())
        || receipt.get("png").and_then(JsonValue::as_str) != Some(reported_path)
        || receipt.get("w").and_then(JsonValue::as_u64) != Some(session.window)
        || result.get("w").and_then(JsonValue::as_u64) != Some(session.window)
        || receipt.get("capture_kind").and_then(JsonValue::as_str) != Some("pixels")
        || result.get("capture_kind").and_then(JsonValue::as_str) != Some("pixels")
        || receipt.get("sz") != result.get("sz")
    {
        return Err("PNG receipt does not match the selected guest window".into());
    }
    if !matches_process_birth(&receipt, session.birth.as_deref()) {
        return Err("PNG receipt does not match the selected process birth".into());
    }
    let receipt_hash = receipt
        .get("sha256")
        .and_then(JsonValue::as_str)
        .ok_or("Missing receipt digest")?;
    if reported_hash.is_some_and(|reported| reported != receipt_hash) {
        return Err("PNG reply digest does not match its receipt".into());
    }
    Ok((
        open_frame_artifact(&session.artifacts, path, MAX_PNG_BYTES)?,
        receipt_hash.to_owned(),
    ))
}

fn verified_frame_png(
    session: &Session,
    result: &JsonValue,
    pixels: [u32; 2],
    reported_hash: Option<&str>,
) -> Result<(Vec<u8>, String), String> {
    let (file, receipt_hash) = open_frame_png(session, result, reported_hash)?;
    let png = read_frame_artifact(file, MAX_PNG_BYTES)?;
    if !png.starts_with(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
        || png.get(16..20) != Some(&pixels[0].to_be_bytes())
        || png.get(20..24) != Some(&pixels[1].to_be_bytes())
    {
        return Err("PNG dimensions disagree with the verified frame".into());
    }
    // Verify the exact buffer consumed by the decoder.
    let sha256 = frame_digest(sha256_hash(&png));
    if receipt_hash != sha256 {
        return Err("PNG bytes do not match the verified digest".into());
    }
    Ok((png, sha256))
}

fn frame_digest(hash: [u8; 32]) -> String {
    hash.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn open_frame_artifact(directory: &Path, path: &Path, limit: u64) -> Result<fs::File, String> {
    open_frame_artifact_with_open(directory, path, limit, open_artifact)
}

fn open_frame_artifact_with_open(
    directory: &Path,
    path: &Path,
    limit: u64,
    open: impl FnOnce(&Path) -> io::Result<fs::File>,
) -> Result<fs::File, String> {
    if !path.is_absolute() {
        return Err("Frame file is outside the admitted artifact directory".into());
    }
    let expected = fs::canonicalize(path).map_err(|error| format!("Read frame path: {error}"))?;
    if expected.parent() != Some(directory) {
        return Err("Frame file is outside the admitted artifact directory".into());
    }
    let file = open(path).map_err(|error| format!("Open frame file: {error}"))?;
    #[cfg(windows)]
    if opened_artifact_path(&file).map_err(|_| "Could not verify the opened frame path")?
        != expected
    {
        return Err("The opened frame path does not match the admitted artifact".into());
    }
    let metadata = file
        .metadata()
        .map_err(|error| format!("Frame file: {error}"))?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;

        if metadata.file_attributes() & 0x400 != 0 {
            return Err("Frame file is a reparse point".into());
        }
    }
    if !metadata.is_file() || metadata.len() > limit {
        return Err("Frame file is not a bounded regular file".into());
    }
    Ok(file)
}

fn read_frame_artifact(file: fs::File, limit: u64) -> Result<Vec<u8>, String> {
    let mut bytes = Vec::new();
    file.take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| format!("Read frame file: {error}"))?;
    if bytes.len() as u64 > limit {
        return Err("Frame file exceeds its size limit".into());
    }
    Ok(bytes)
}

#[cfg(all(test, windows))]
mod stdio_tests {
    use super::*;
    use std::{env, io::Cursor, process::ExitStatus};

    fn fixture_command(mode: &str) -> Command {
        let mut command = Command::new(env::current_exe().expect("Rust test executable"));
        command
            .args([
                "--exact",
                "remote_client::stdio_tests::pipe_fixture",
                "--nocapture",
                "--test-threads=1",
            ])
            .env("MSS_DESKTOP_PIPE_FIXTURE", mode)
            .stdin(StdioConfig::piped())
            .stdout(StdioConfig::piped());
        command
    }

    fn fixture(mode: &str) -> Child {
        fixture_command(mode)
            .spawn()
            .expect("start owned stdio test child")
    }

    fn assert_app_request(request: &str, name: &str, id: &str) {
        let request = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
        let params = request.get("params").unwrap();
        assert_eq!(params.get("name").and_then(JsonValue::as_str), Some(name));
        let args = params.get("arguments").unwrap();
        assert_eq!(args.get("app_id").and_then(JsonValue::as_str), Some(id));
    }

    fn fixture_neighbor_ready(request: &mut String, output: &mut impl Write) {
        request.clear();
        io::stdin().read_line(request).unwrap();
        assert_app_request(
            request,
            "mss_status",
            "app_00000000000000000000000000000002",
        );
        writeln!(
            output,
            r#"{{"jsonrpc":"2.0","id":2,"result":{{"isError":false,"structuredContent":{{"state":"READY"}}}}}}"#
        )
        .unwrap();
        output.flush().unwrap();
    }

    #[test]
    fn pipe_fixture() {
        let Ok(mode) = env::var("MSS_DESKTOP_PIPE_FIXTURE") else {
            return;
        };
        if mode == "not-reading" {
            thread::sleep(Duration::from_secs(10));
            return;
        }
        {
            let mut output = io::stdout().lock();
            writeln!(output, "\nMSS_FIXTURE_READY").unwrap();
            output.flush().unwrap();
        }
        let mut request = String::new();
        io::stdin().read_line(&mut request).unwrap();
        if let Some(case) = mode.strip_prefix("startup-eof:") {
            assert!(
                request.is_empty(),
                "no initialize request after pipe setup failure"
            );
            match case {
                "output" => {
                    let mut output = io::stdout().lock();
                    for _ in 0..32 {
                        output.write_all(&[b'x'; 8192]).unwrap();
                    }
                    output.flush().unwrap();
                }
                "hold" => thread::sleep(Duration::from_secs(10)),
                _ => panic!("Unexpected startup EOF fixture"),
            }
            std::process::exit(0);
        }
        assert!(!request.is_empty(), "request was sent exactly once");
        if mode == "early-exit" {
            std::process::exit(0);
        }
        if mode == "nonzero" {
            std::process::exit(5);
        }
        #[cfg(windows)]
        if mode == "nonzero-after-eof" {
            request.clear();
            assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
            std::process::exit(5);
        }
        #[cfg(windows)]
        if mode == "broken-stderr-cleanup" {
            check_broken_stderr_cleanup();
            return;
        }
        #[cfg(windows)]
        if mode == "locked-stderr-cleanup" {
            check_locked_stderr_cleanup();
            return;
        }
        if mode == "live-stderr-cleanup" {
            check_failed_router_cleanup();
            request.clear();
            assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
            return;
        }
        if mode == "hang-on-eof" {
            thread::sleep(Duration::from_secs(10));
            return;
        }
        if let Some(fixture) = mode.strip_prefix("retained-grab-response:") {
            let (case, metadata) = fixture.split_once(':').unwrap();
            let initialization = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            assert_eq!(
                initialization.get("method").and_then(JsonValue::as_str),
                Some("initialize")
            );
            let capability = match case {
                "legacy" => String::new(),
                "malformed" => {
                    format!(r#","experimental":{{"{RETAINED_GRAB_METADATA_CAPABILITY}":true}}"#)
                }
                _ => format!(r#","experimental":{{"{RETAINED_GRAB_METADATA_CAPABILITY}":{{}}}}"#),
            };
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"protocolVersion":"2025-06-18","serverInfo":{{"name":"mss","version":"1.0.0"}},"capabilities":{{"tools":{{}}{capability}}}}}}}"#
            ).unwrap();
            output.flush().unwrap();
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            let notification = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            assert_eq!(
                notification.get("method").and_then(JsonValue::as_str),
                Some("notifications/initialized")
            );
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            let session = owned_session_fixture();
            assert_app_request(&request, "mss_grab", &session.id);
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let args = parsed.get("params").unwrap().get("arguments").unwrap();
            assert_eq!(
                args.get("w").and_then(JsonValue::as_u64),
                Some(session.window)
            );
            assert!(args.get("preview").is_none());
            let compact = !matches!(case, "legacy" | "malformed");
            if compact {
                assert_eq!(args.get("metadata_only"), Some(&JsonValue::Bool(true)));
            } else {
                assert!(args.get("metadata_only").is_none());
            }
            let image = if !compact || case == "oversized" {
                format!(
                    r#","content":[{{"type":"image","mimeType":"image/png","data":"{}"}}]"#,
                    "eHh4".repeat(275_000)
                )
            } else {
                String::new()
            };
            let written = writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":2,"result":{{"isError":false,"structuredContent":{metadata}{image}}}}}"#
            ).and_then(|()| output.flush());
            if case != "oversized" {
                written.unwrap();
            }
        } else if mode == "recording-headroom" {
            let mut output = io::stdout().lock();
            let session = owned_session_fixture();
            for (id, tool) in [(1, "mss_grab"), (2, "mss_ui_tree")] {
                if id == 2 {
                    request.clear();
                    io::stdin().read_line(&mut request).unwrap();
                }
                assert_app_request(&request, tool, &session.id);
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":{id},"result":{{"isError":true,"structuredContent":{{"code":"CAPTURE_UNVERIFIED"}}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
            }
        } else if let Some(case) = mode.strip_prefix("owner-recheck-response:") {
            let session = owned_session_fixture();
            assert_app_request(&request, "mss_recheck_cleanup", &session.id);
            let mut receipt = object([
                ("app_id", session.id.into()),
                ("pid", session.pid.into()),
                ("app_birth_utc", session.birth.unwrap().into()),
                ("state", "CLOSED".into()),
                ("cleanup_publication", "VERIFIED".into()),
            ]);
            let fields = receipt.as_object_mut().unwrap();
            let flag = match case {
                "unavailable" => {
                    fields.clear();
                    fields.insert("code".into(), "UNKNOWN_APP".into());
                    "true"
                }
                "flag" => r#""false""#,
                _ => "false",
            };
            match case {
                "closed" | "flag" | "unavailable" => {}
                "failed" => {
                    fields.insert("state".into(), "FAILED_CLOSED".into());
                }
                "coordination-pending" => {
                    fields.insert("state".into(), "CLEANUP_PENDING".into());
                    fields.insert("code".into(), "COORDINATION_UNAVAILABLE".into());
                    fields.insert("cleanup_reason".into(), "COORDINATION_UNAVAILABLE".into());
                    fields.insert("cleanup_publication".into(), "NOT_VERIFIED".into());
                }
                "pending" | "bad-pending" => {
                    fields.insert("state".into(), "CLEANUP_PENDING".into());
                    fields.insert("cleanup_reason".into(), "LAUNCHER_EXIT_UNCONFIRMED".into());
                    if case == "pending" {
                        fields.remove("cleanup_publication");
                    }
                }
                "legacy" => {
                    fields.remove("cleanup_publication");
                }
                "unpublished" => {
                    fields.insert("cleanup_publication".into(), "NOT_VERIFIED".into());
                }
                "birth" => {
                    fields.insert(
                        "app_birth_utc".into(),
                        "2026-11-07T07:02:42.3335100Z".into(),
                    );
                }
                "missing-birth" => {
                    fields.remove("app_birth_utc");
                }
                "pid" => {
                    fields.insert("pid".into(), (session.pid + 1).into());
                }
                "app" => {
                    fields.insert(
                        "app_id".into(),
                        "app_00000000000000000000000000000002".into(),
                    );
                }
                "archive" => {
                    fields.insert("source_evidence".into(), JsonValue::Null);
                }
                _ => panic!("unknown recheck fixture case"),
            }
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":{flag},"structuredContent":{}}}}}"#,
                receipt.serialize_json(),
            )
            .unwrap();
            output.flush().unwrap();
            fixture_neighbor_ready(&mut request, &mut output);
        } else if let Some(case) = mode.strip_prefix("close-response:") {
            let session = owned_session_fixture();
            let (rollback, case) = case
                .strip_prefix("rollback:")
                .map_or((false, case), |case| (true, case));
            let birth = session.birth.as_deref().unwrap();
            let (state, pid, flag) = match case {
                "graceful" | "legacy-birth" => ("CLOSED", session.pid, "false"),
                "failed" | "wrong-birth" | "missing-birth" | "invalid-birth" => {
                    ("FAILED_CLOSED", session.pid, "false")
                }
                "pending" => ("CLEANUP_PENDING", session.pid, "false"),
                "pending-refusal" => ("CLEANUP_PENDING", session.pid, "true"),
                "foreign-pid" => ("FAILED_CLOSED", session.pid + 1, "false"),
                "malformed" => ("FAILED_CLOSED", session.pid, r#""false""#),
                "missing-result" => ("FAILED_CLOSED", session.pid, "false"),
                _ => panic!("unknown close fixture case"),
            };
            let mut output = io::stdout().lock();
            if rollback {
                let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
                let params = parsed.get("params").unwrap();
                assert_eq!(
                    params.get("name").and_then(JsonValue::as_str),
                    Some("mss_launch_app")
                );
                assert_eq!(
                    params
                        .get("arguments")
                        .unwrap()
                        .get("profile")
                        .and_then(JsonValue::as_str),
                    Some("todo")
                );
                let mut launch = object([
                    ("app_id", session.id.clone().into()),
                    ("profile", "wrong-profile".into()),
                    ("state", "READY".into()),
                    ("pid", session.pid.into()),
                ]);
                if case != "legacy-birth" {
                    launch
                        .as_object_mut()
                        .unwrap()
                        .insert("app_birth_utc".into(), birth.into());
                }
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":false,"structuredContent":{}}}}}"#,
                    launch.serialize_json(),
                )
                .unwrap();
                output.flush().unwrap();
                request.clear();
                io::stdin().read_line(&mut request).unwrap();
            }
            assert_app_request(&request, "mss_close_app", &session.id);
            let receipt = if case == "missing-result" {
                JsonValue::Null
            } else {
                let mut receipt = object([
                    ("app_id", session.id.clone().into()),
                    ("pid", pid.into()),
                    ("state", state.into()),
                    ("code", state.into()),
                ]);
                let observed_birth = match case {
                    "wrong-birth" => Some("2026-11-07T07:02:42.3335100Z".into()),
                    "invalid-birth" => Some(JsonValue::Null),
                    "missing-birth" | "legacy-birth" | "pending" | "pending-refusal" => None,
                    _ => Some(birth.into()),
                };
                if let Some(observed_birth) = observed_birth {
                    receipt
                        .as_object_mut()
                        .unwrap()
                        .insert("app_birth_utc".into(), observed_birth);
                }
                receipt
            };
            let id = if rollback { 2 } else { 1 };
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":{id},"result":{{"isError":{flag},"structuredContent":{}}}}}"#,
                receipt.serialize_json(),
            )
            .unwrap();
            output.flush().unwrap();

            if rollback {
                request.clear();
                assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
            } else {
                fixture_neighbor_ready(&mut request, &mut output);
            }
        } else if let Some(case) = mode.strip_prefix("recording-disconnect:") {
            let session = owned_session_fixture();
            let first = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let name = first
                .get("params")
                .unwrap()
                .get("name")
                .and_then(JsonValue::as_str);
            if name == Some("mss_grab") {
                assert_app_request(&request, "mss_grab", &session.id);
                // Leave the older optional observation unanswered until the parent closes stdin.
                let mut remaining = Vec::new();
                io::stdin().read_to_end(&mut remaining).unwrap();
                assert!(
                    remaining.is_empty(),
                    "no lifecycle request followed the lost observation"
                );
                eprintln!("Optional observation timed out before any lifecycle request.");
                return;
            }
            if case == "lost-close" {
                assert_app_request(&request, "mss_close_app", &session.id);
                let mut remaining = Vec::new();
                io::stdin().read_to_end(&mut remaining).unwrap();
                assert!(
                    remaining.is_empty(),
                    "the unanswered close must not be repeated"
                );
                eprintln!("Received one scoped close and withheld its reply until EOF.");
                return;
            }
            let (tool, receipt) = match case {
                "close" => (
                    "mss_close_app",
                    object([
                        ("app_id", session.id.clone().into()),
                        ("pid", session.pid.into()),
                        ("app_birth_utc", session.birth.as_deref().unwrap().into()),
                        ("state", "CLOSED".into()),
                    ]),
                ),
                "detach" => (
                    "mss_detach_app",
                    object([
                        ("app_id", session.id.clone().into()),
                        ("state", "DETACHED".into()),
                        ("app_closed", false.into()),
                    ]),
                ),
                _ => panic!("Unknown recording disconnect fixture"),
            };
            assert_app_request(&request, tool, &session.id);
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":false,"structuredContent":{}}}}}"#,
                receipt.serialize_json(),
            )
            .unwrap();
            output.flush().unwrap();
            fixture_neighbor_ready(&mut request, &mut output);
        } else if let Some(case) = mode.strip_prefix("ready-launch-loss:") {
            let session = owned_session_fixture();
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = parsed.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_launch_app")
            );
            assert_eq!(
                params
                    .get("arguments")
                    .unwrap()
                    .get("profile")
                    .and_then(JsonValue::as_str),
                Some("todo")
            );
            let artifact_dir = std::env::temp_dir();
            let record = object([
                ("app_id", session.id.clone().into()),
                ("profile", "todo".into()),
                ("state", "READY".into()),
                ("startup_failed", JsonValue::Bool(false)),
                ("owner", JsonValue::Bool(case != "non-owner")),
                ("pid", session.pid.into()),
                ("app_birth_utc", session.birth.as_deref().unwrap().into()),
                ("artifact_dir", artifact_dir.to_str().unwrap().into()),
            ]);
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":false,"structuredContent":{}}}}}"#,
                record.serialize_json(),
            )
            .unwrap();
            output.flush().unwrap();
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            assert_app_request(&request, "mss_status", &session.id);
            if case == "rollback" {
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":2,"result":{{"structuredContent":{{"pid":{},"windows":[]}}}}}}"#,
                    session.pid,
                )
                .unwrap();
                output.flush().unwrap();
                request.clear();
                io::stdin().read_line(&mut request).unwrap();
                assert_app_request(&request, "mss_close_app", &session.id);
            }
        } else if let Some(case) = mode.strip_prefix("launch-recheck:") {
            let session = owned_session_fixture();
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = parsed.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_launch_app")
            );
            assert_eq!(
                params
                    .get("arguments")
                    .unwrap()
                    .get("profile")
                    .and_then(JsonValue::as_str),
                Some("todo")
            );
            let mut record = object([
                ("app_id", session.id.clone().into()),
                ("profile", "todo".into()),
                ("state", "FAILED_CLOSED".into()),
                ("startup_failed", JsonValue::Bool(true)),
                ("code", "LAUNCH_FAILED".into()),
                ("pid", session.pid.into()),
                ("app_birth_utc", session.birth.as_deref().unwrap().into()),
                ("cleanup_publication", "NOT_VERIFIED".into()),
            ]);
            let mut output = io::stdout().lock();
            let send = |output: &mut dyn Write, id, is_error, body: &JsonValue| {
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":{id},"result":{{"isError":{is_error},"structuredContent":{}}}}}"#,
                    body.serialize_json()
                )
                .unwrap();
                output.flush().unwrap();
            };
            if case == "bad-initial" {
                record
                    .as_object_mut()
                    .unwrap()
                    .insert("profile".into(), "other".into());
            }
            send(&mut output, 1, case != "not-error", &record);
            if matches!(case, "bad-initial" | "not-error") {
                fixture_neighbor_ready(&mut request, &mut output);
                return;
            }
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            assert_app_request(&request, "mss_recheck_cleanup", &session.id);
            if case == "lost" {
                return;
            }
            let fields = record.as_object_mut().unwrap();
            fields.remove("code");
            fields.insert("cleanup_publication".into(), "VERIFIED".into());
            match case {
                "terminal" => {}
                "wrong-birth" => {
                    fields.insert("app_birth_utc".into(), "different".into());
                }
                "wrong-app" => {
                    fields.insert(
                        "app_id".into(),
                        "app_00000000000000000000000000000002".into(),
                    );
                }
                "wrong-profile" => {
                    fields.insert("profile".into(), "other".into());
                }
                "unpublished" => {
                    fields.insert("cleanup_publication".into(), "NOT_VERIFIED".into());
                }
                "pending" => {
                    fields.insert("state".into(), "CLEANUP_PENDING".into());
                    fields.insert("cleanup_publication".into(), "NOT_VERIFIED".into());
                    fields.insert("cleanup_reason".into(), "COORDINATION_UNAVAILABLE".into());
                }
                _ => panic!("unknown launch recheck fixture: {case}"),
            }
            send(&mut output, 2, false, &record);
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            assert_app_request(
                &request,
                "mss_status",
                "app_00000000000000000000000000000002",
            );
            send(&mut output, 3, false, &object([("state", "READY".into())]));
            request.clear();
            assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
        } else if mode == "launch-cleanup:initial" {
            let request_json = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = request_json.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_launch_app")
            );
            assert_eq!(
                params
                    .get("arguments")
                    .unwrap()
                    .get("profile")
                    .and_then(JsonValue::as_str),
                Some("todo")
            );
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":true,"structuredContent":{{"app_id":"app_00000000000000000000000000000001","profile":"todo","state":"CLEANUP_PENDING","startup_failed":true,"code":"LAUNCH_FAILED","pid":null,"app_birth_utc":null}}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
            fixture_neighbor_ready(&mut request, &mut output);
        } else if mode == "detach-response:pending" {
            let expected = owned_session_fixture().id;
            assert_app_request(&request, "mss_detach_app", &expected);
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":true,"structuredContent":{{"code":"CLEANUP_PENDING"}}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
            fixture_neighbor_ready(&mut request, &mut output);
        } else if let Some(case) = mode.strip_prefix("attachment-response:") {
            let expected = owned_session_fixture().id;
            let foreign = "app_00000000000000000000000000000002";
            assert_app_request(&request, "mss_attach_app", &expected);
            let mut output = io::stdout().lock();
            let pending = r#"{"code":"CLEANUP_PENDING"}"#;
            let (flag, receipt) = match case {
                "already-attached" => ("true", r#"{"code":"ALREADY_ATTACHED"}"#.into()),
                "bad-attach-flag" => (r#""true""#, pending.into()),
                "wrong-error-id" => (
                    "true",
                    format!(r#"{{"code":"CLEANUP_PENDING","app_id":"{foreign}"}}"#),
                ),
                "wrong-owner" => (
                    "false",
                    format!(r#"{{"app_id":"{expected}","owner":true}}"#),
                ),
                "wrong-attach-id" => (
                    "false",
                    format!(r#"{{"app_id":"{foreign}","owner":false}}"#),
                ),
                "rollback-pending" | "rollback-unknown" => (
                    "false",
                    format!(r#"{{"app_id":"{expected}","owner":false}}"#),
                ),
                _ => ("true", pending.into()),
            };
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":{flag},"structuredContent":{receipt}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();

            let detach = match case {
                "release" => Some((
                    "false",
                    format!(r#"{{"app_id":"{expected}","state":"DETACHED","app_closed":false}}"#),
                )),
                "still-pending" | "rollback-pending" => Some(("true", pending.into())),
                "wrong-release-id" => Some((
                    "false",
                    format!(r#"{{"app_id":"{foreign}","state":"DETACHED","app_closed":false}}"#),
                )),
                "closed-guest" | "rollback-unknown" => Some((
                    "false",
                    format!(r#"{{"app_id":"{expected}","state":"DETACHED","app_closed":true}}"#),
                )),
                "bad-detach-flag" => Some((
                    r#""false""#,
                    format!(r#"{{"app_id":"{expected}","state":"DETACHED","app_closed":false}}"#),
                )),
                "guessed-absence" => Some(("true", r#"{"code":"NOT_ATTACHED"}"#.into())),
                _ => None,
            };
            if let Some((flag, receipt)) = detach {
                let mut request = String::new();
                io::stdin().read_line(&mut request).unwrap();
                assert_app_request(&request, "mss_detach_app", &expected);
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":2,"result":{{"isError":{flag},"structuredContent":{receipt}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
            }
            if case == "wrong-release-id" {
                let mut request = String::new();
                if io::stdin().read_line(&mut request).unwrap() > 0 {
                    assert_app_request(&request, "mss_status", foreign);
                    writeln!(
                        output,
                        r#"{{"jsonrpc":"2.0","id":3,"result":{{"isError":false,"structuredContent":{{"state":"READY"}}}}}}"#
                    ).unwrap();
                    output.flush().unwrap();
                }
            }
        } else if let Some((directory, readback)) = mode
            .strip_prefix("resize-readback:")
            .map(|directory| (directory, true))
            .or_else(|| {
                mode.strip_prefix("resize-verified:")
                    .map(|directory| (directory, false))
            })
        {
            let directory = Path::new(directory);
            let session = owned_session_fixture();
            let mut output = io::stdout().lock();
            let send = |output: &mut dyn Write, id, result: &str| {
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":{id},"result":{{"isError":false,"structuredContent":{result}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
            };
            assert_app_request(&request, "mss_status", &session.id);
            send(&mut output, 1, r#"{"pid":42,"w":[{"i":7}]}"#);

            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            assert_app_request(&request, "mss_resize", &session.id);
            let params = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let args = params.get("params").unwrap().get("arguments").unwrap();
            assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
            assert_eq!(args.get("width").and_then(JsonValue::as_u64), Some(1));
            assert_eq!(args.get("height").and_then(JsonValue::as_u64), Some(1));
            send(
                &mut output,
                2,
                &fs::read_to_string(directory.join("resize-response.json")).unwrap(),
            );

            if readback {
                request.clear();
                io::stdin().read_line(&mut request).unwrap();
                assert_app_request(&request, "mss_grab", &session.id);
                let params = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
                let args = params.get("params").unwrap().get("arguments").unwrap();
                assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
                assert_eq!(args.get("preview"), Some(&JsonValue::Bool(true)));
                assert_eq!(args.as_object().unwrap().len(), 3);
                send(
                    &mut output,
                    3,
                    &fs::read_to_string(directory.join("fresh.json")).unwrap(),
                );
            }

            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            assert_app_request(
                &request,
                "mss_status",
                "app_00000000000000000000000000000002",
            );
            send(
                &mut output,
                if readback { 4 } else { 3 },
                r#"{"state":"READY"}"#,
            );
            request.clear();
            assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
        } else if let Some(tool) = mode.strip_prefix("unknown-shared-status:") {
            let (tool, readback) = match tool.split_once(':') {
                Some((tool, directory)) => (tool, Some(Path::new(directory))),
                None => (tool, None),
            };
            let session = owned_session_fixture();
            let neighbor = "app_00000000000000000000000000000002";
            let mut output = io::stdout().lock();
            let send = |output: &mut dyn Write, id, is_error, body: &str| {
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":{id},"result":{{"isError":{is_error},"structuredContent":{body}}}}}"#,
                )
                .unwrap();
                output.flush().unwrap();
            };
            assert_app_request(&request, "mss_status", &session.id);
            send(
                &mut output,
                1,
                false,
                r#"{"pid":42,"state":"OUTCOME_UNKNOWN","w":[{"i":7,"sz":[800,600],"px":[800,600],"dpi":1}],"activity":{"user_seq":9}}"#,
            );
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = parsed.get("params").unwrap();
            let mut next_id = 2;
            if params.get("name").and_then(JsonValue::as_str) == Some(tool) {
                // Keep the fixture responsive on the baseline, as the Router would be.
                assert_app_request(&request, tool, &session.id);
                send(&mut output, next_id, true, r#"{"code":"OUTCOME_UNKNOWN"}"#);
                next_id += 1;
                request.clear();
                io::stdin().read_line(&mut request).unwrap();
            }
            assert_app_request(&request, "mss_status", &session.id);
            send(
                &mut output,
                next_id,
                false,
                r#"{"state":"OUTCOME_UNKNOWN"}"#,
            );
            request.clear();
            io::stdin().read_line(&mut request).unwrap();
            next_id += 1;
            if let Some(directory) = readback {
                assert_app_request(&request, "mss_grab", &session.id);
                let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
                let args = parsed.get("params").unwrap().get("arguments").unwrap();
                assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
                assert_eq!(args.get("preview"), Some(&JsonValue::Bool(true)));
                assert_eq!(args.as_object().unwrap().len(), 3);
                send(
                    &mut output,
                    next_id,
                    false,
                    &fs::read_to_string(directory.join("fresh.json")).unwrap(),
                );
                next_id += 1;
                request.clear();
                io::stdin().read_line(&mut request).unwrap();
            }
            assert_app_request(&request, "mss_status", neighbor);
            send(&mut output, next_id, false, r#"{"state":"READY"}"#);
            request.clear();
            assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0);
        } else if let Some(case) = mode.strip_prefix("resize-response:") {
            let request = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = request.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_status")
            );
            let expected_app = owned_session_fixture().id;
            assert_eq!(
                params
                    .get("arguments")
                    .unwrap()
                    .get("app_id")
                    .and_then(JsonValue::as_str),
                Some(expected_app.as_str())
            );
            let mut output = io::stdout().lock();
            writeln!(output, r#"{{"jsonrpc":"2.0","id":1,"result":{{"structuredContent":{{"pid":42,"w":[{{"i":7}}]}}}}}}"#)
                .unwrap();
            output.flush().unwrap();

            let mut resize = String::new();
            io::stdin().read_line(&mut resize).unwrap();
            let resize = JsonValue::deserialize_json_strict(resize.trim_end()).unwrap();
            let params = resize.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_resize")
            );
            let args = params.get("arguments").unwrap();
            assert_eq!(
                args.get("app_id").and_then(JsonValue::as_str),
                Some(expected_app.as_str())
            );
            assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
            assert_eq!(args.get("width").and_then(JsonValue::as_u64), Some(800));
            assert_eq!(args.get("height").and_then(JsonValue::as_u64), Some(600));
            if case.starts_with("storage-") {
                assert_eq!(args.get("preview"), Some(&JsonValue::Bool(true)));
            }
            let receipt = match case {
                "direct" => r#"{"code":"CONTROL_REQUIRED"}"#,
                "preflight" => {
                    r#"{"code":"CONTROL_REQUIRED","operation_state":"FAILED","effect":"NOT_APPLIED"}"#
                }
                "cancelled" => {
                    r#"{"code":"CANCELLED","operation_state":"CANCELLED","operation_code":"CONTROL_REVOKED","effect":"NOT_DISPATCHED"}"#
                }
                "unknown" => r#"{"code":"OUTCOME_UNKNOWN","effect":"OUTCOME_UNKNOWN"}"#,
                "inconsistent" => {
                    r#"{"code":"CANCELLED","operation_state":"CANCELLED","operation_code":"CONTROL_REVOKED","effect":"OUTCOME_UNKNOWN"}"#
                }
                "revoked" => r#"{"code":"NOT_ATTACHED"}"#,
                "storage-pressure" => {
                    r#"{"code":"STORAGE_PRESSURE","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000001","operation_sequence":1}"#
                }
                "storage-unverified" => {
                    r#"{"code":"STORAGE_UNVERIFIED","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000002","operation_sequence":2}"#
                }
                "storage-quota-exhausted" => {
                    r#"{"code":"STORAGE_QUOTA_EXHAUSTED","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000003","operation_sequence":3}"#
                }
                "storage-quota-unverified" => {
                    r#"{"code":"STORAGE_QUOTA_UNVERIFIED","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000004","operation_sequence":4}"#
                }
                "storage-unjournaled" => r#"{"code":"STORAGE_PRESSURE","effect":"NOT_DISPATCHED"}"#,
                "storage-unknown" => {
                    r#"{"code":"STORAGE_UNVERIFIED","operation_state":"OUTCOME_UNKNOWN","effect":"OUTCOME_UNKNOWN","operation_id":"op_00000000000000000000000000000002","operation_sequence":2}"#
                }
                "storage-bad-id" => {
                    r#"{"code":"STORAGE_PRESSURE","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_0","operation_sequence":1}"#
                }
                "storage-float-sequence" => {
                    r#"{"code":"STORAGE_UNVERIFIED","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000002","operation_sequence":2.0}"#
                }
                "storage-mismatched-code" => {
                    r#"{"code":"STORAGE_PRESSURE","operation_state":"FAILED","effect":"NOT_APPLIED","operation_id":"op_00000000000000000000000000000001","operation_sequence":1,"operation_code":"WINDOW_UNVERIFIED"}"#
                }
                "resized-wrong-window" => {
                    r#"{"code":"RESIZED","operation_state":"APPLIED","effect":"VERIFIED","layout_size":[800,600],"dpi":1,"status":{"pid":42,"w":[{"i":8}]}}"#
                }
                "resized-bad-geometry" => {
                    r#"{"code":"RESIZED","operation_state":"APPLIED","effect":"VERIFIED"}"#
                }
                "unchanged-bad-geometry" => {
                    r#"{"code":"UNCHANGED","operation_state":"APPLIED","effect":"VERIFIED"}"#
                }
                _ => panic!("unknown resize fixture case"),
            };
            let actual_result = matches!(
                case,
                "resized-wrong-window" | "resized-bad-geometry" | "unchanged-bad-geometry"
            );
            let is_error = !actual_result;
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":2,"result":{{"isError":{is_error},"structuredContent":{receipt}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
            if actual_result || case.starts_with("storage-") {
                let mut neighbor = String::new();
                io::stdin().read_line(&mut neighbor).unwrap();
                assert_app_request(
                    &neighbor,
                    "mss_status",
                    "app_00000000000000000000000000000002",
                );
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":3,"result":{{"structuredContent":{{"state":"READY"}}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
            }
        } else if let Some(spec) = mode.strip_prefix("input-response:") {
            let (tool, case) = spec.split_once(':').unwrap();
            let request = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = request.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_status")
            );
            let app_id = owned_session_fixture().id;
            assert_eq!(
                params
                    .get("arguments")
                    .unwrap()
                    .get("app_id")
                    .and_then(JsonValue::as_str),
                Some(app_id.as_str())
            );
            let mut output = io::stdout().lock();
            let selected = if case == "local-geometry" {
                r#"{"i":7,"sz":[801,600],"px":[801,600],"dpi":1}"#
            } else {
                r#"{"i":7,"sz":[800,600],"px":[800,600],"dpi":1}"#
            };
            let (neighbors, closed) = match case {
                "bad-live" => (r#",{"i":8},{"i":8}"#, ""),
                "bad-closed" => ("", r#","closed":[{"i":7.0}]"#),
                _ => ("", ""),
            };
            let status = format!(
                r#"{{"pid":42,"activity":{{"user_seq":9}},"w":[{selected}{neighbors}]{closed}}}"#
            );
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"structuredContent":{status}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();

            let mut input = String::new();
            let received = io::stdin().read_line(&mut input).unwrap();
            if matches!(case, "bad-live" | "bad-closed" | "local-geometry") {
                assert_eq!(
                    received, 0,
                    "input was sent without verified window geometry"
                );
                return;
            }
            let input = JsonValue::deserialize_json_strict(input.trim_end()).unwrap();
            let params = input.get("params").unwrap();
            assert_eq!(params.get("name").and_then(JsonValue::as_str), Some(tool));
            let args = params.get("arguments").unwrap();
            assert_eq!(
                args.get("app_id").and_then(JsonValue::as_str),
                Some(app_id.as_str())
            );
            assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
            assert_eq!(args.get("if_user_seq").and_then(JsonValue::as_u64), Some(9));
            let guarded = matches!(case, "stale" | "malformed-stale" | "stale-key");
            assert_eq!(
                args.get("if_frame_sequence").and_then(JsonValue::as_u64),
                (guarded && tool == "mss_ui_mouse").then_some(4)
            );
            let (is_error, receipt) = match case {
                "current" | "omitted-flag" | "string-flag" | "number-flag" | "null-flag" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"DISPATCHED","effect":"NOT_VERIFIED","native_ack":{"ok":1}}"#,
                ),
                "release" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"APPLIED","effect":"NOT_VERIFIED","native_ack":{"ok":1}}"#,
                ),
                "missing" => (false, r#"{}"#),
                "boolean" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"DISPATCHED","effect":"NOT_VERIFIED","native_ack":{"ok":true}}"#,
                ),
                "float" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"DISPATCHED","effect":"NOT_VERIFIED","native_ack":{"ok":1.0}}"#,
                ),
                "unverified-operation" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"OUTCOME_UNKNOWN","effect":"NOT_VERIFIED","native_ack":{"ok":1}}"#,
                ),
                "verified-effect" => (
                    false,
                    r#"{"code":"DISPATCHED","operation_state":"DISPATCHED","effect":"VERIFIED","native_ack":{"ok":1}}"#,
                ),
                "refusal" => (
                    true,
                    r#"{"code":"CONTROL_REQUIRED","operation_state":"FAILED","effect":"NOT_VERIFIED"}"#,
                ),
                "control-direct" => (true, r#"{"code":"CONTROL_REQUIRED"}"#),
                "control-failed" => (
                    true,
                    r#"{"code":"CONTROL_REQUIRED","operation_state":"FAILED","effect":"NOT_VERIFIED","operation_id":"op_00000000000000000000000000000001","operation_sequence":3}"#,
                ),
                "control-cancelled" => (
                    true,
                    r#"{"code":"CANCELLED","operation_code":"CONTROL_REVOKED","operation_state":"CANCELLED","effect":"NOT_DISPATCHED","operation_id":"op_00000000000000000000000000000001","operation_sequence":3}"#,
                ),
                "control-malformed" => (
                    true,
                    r#"{"code":"CONTROL_REQUIRED","operation_state":"FAILED","effect":"NOT_VERIFIED","operation_id":"op_wrong","operation_sequence":3}"#,
                ),
                "control-contradictory-ack" => {
                    (true, r#"{"code":"CONTROL_REQUIRED","native_ack":{"ok":1}}"#)
                }
                "control-unknown" => (
                    true,
                    r#"{"code":"OUTCOME_UNKNOWN","operation_state":"OUTCOME_UNKNOWN","effect":"OUTCOME_UNKNOWN"}"#,
                ),
                "unavailable" => (
                    true,
                    r#"{"code":"REMOTE_UNAVAILABLE","operation_state":"FAILED","effect":"NOT_VERIFIED"}"#,
                ),
                "stale" | "stale-key" => (
                    true,
                    r#"{"code":"STALE_FRAME","operation_code":"STALE_FRAME","operation_state":"CANCELLED","effect":"NOT_DISPATCHED"}"#,
                ),
                "malformed-stale" => (
                    true,
                    r#"{"code":"STALE_FRAME","operation_code":"STALE_FRAME","operation_state":"CANCELLED","effect":"OUTCOME_UNKNOWN"}"#,
                ),
                "router-geometry" => (
                    true,
                    r#"{"code":"STALE_GEOMETRY","operation_state":"FAILED","effect":"NOT_VERIFIED","operation_sequence":3,"operation_id":"op_00000000000000000000000000000001"}"#,
                ),
                "unverified-geometry" => (
                    true,
                    r#"{"code":"STALE_GEOMETRY","operation_state":"FAILED","effect":"NOT_VERIFIED","operation_sequence":3}"#,
                ),
                _ => panic!("unknown input fixture case"),
            };
            let error_field = match case {
                "omitted-flag" => String::new(),
                "string-flag" => r#""isError":"true","#.into(),
                "number-flag" => r#""isError":1,"#.into(),
                "null-flag" => r#""isError":null,"#.into(),
                _ => format!(r#""isError":{is_error},"#),
            };
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":2,"result":{{{error_field}"structuredContent":{receipt}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
            if case.starts_with("control-") {
                let mut followup = String::new();
                io::stdin().read_line(&mut followup).unwrap();
                assert_app_request(
                    &followup,
                    "mss_status",
                    "app_00000000000000000000000000000002",
                );
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":3,"result":{{"isError":false,"structuredContent":{{"state":"READY"}}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
                followup.clear();
                assert_eq!(io::stdin().read_line(&mut followup).unwrap(), 0);
            }
            if guarded || matches!(case, "router-geometry" | "unverified-geometry") {
                let mut followup = String::new();
                assert_eq!(
                    io::stdin().read_line(&mut followup).unwrap(),
                    0,
                    "guarded input was replayed"
                );
            }
        } else if let Some(response) = mode.strip_prefix("bound-preview:") {
            let (wire_size, response) = if let Some(wire) = response.strip_prefix("wire:") {
                let (size, response) = wire.split_once(':').unwrap();
                (Some(size.parse::<usize>().unwrap()), response)
            } else {
                (None, response)
            };
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = parsed.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_grab")
            );
            let args = params.get("arguments").unwrap();
            assert_eq!(
                args.get("app_id").and_then(JsonValue::as_str),
                Some(owned_session_fixture().id.as_str())
            );
            assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
            for key in ["preview", "geometry", "frame_binding"] {
                assert_eq!(args.get(key), Some(&JsonValue::Bool(true)));
            }
            let mut output = io::stdout().lock();
            let envelope = format!(
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"structuredContent":{response}}}}}"#
            );
            let padding = wire_size
                .map(|size| size.checked_sub(envelope.len() + 1).unwrap())
                .unwrap_or(0);
            let sent = output
                .write_all(envelope.as_bytes())
                .and_then(|_| io::copy(&mut io::repeat(b' ').take(padding as u64), &mut output))
                .and_then(|_| output.write_all(b"\n"))
                .and_then(|_| output.flush());
            if wire_size.is_none_or(|size| size as u64 <= MAX_REPLY_BYTES) {
                sent.unwrap();
            }
        } else if let Some(case) = mode.strip_prefix("preview-response:") {
            let (code, mapped) = case
                .strip_suffix(":mapped")
                .map_or((case, false), |code| (code, true));
            let request = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = request.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_grab")
            );
            let args = params.get("arguments").unwrap();
            assert_eq!(args.get("w").and_then(JsonValue::as_u64), Some(7));
            assert!(matches!(args.get("preview"), Some(JsonValue::Bool(true))));
            assert_eq!(
                args.get("geometry"),
                mapped.then_some(&JsonValue::Bool(true))
            );
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":true,"structuredContent":{{"code":"{code}"}}}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
        } else if let Some(case) = mode.strip_prefix("discovery:") {
            let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
            let params = parsed.get("params").unwrap();
            assert_eq!(
                params.get("name").and_then(JsonValue::as_str),
                Some("mss_list_instances")
            );
            let args = params.get("arguments").unwrap();
            let scoped = matches!(args.get("shared_ready_only"), Some(JsonValue::Bool(true)));
            let mut output = io::stdout().lock();
            if case == "scope" && !scoped {
                let mut broad = String::from(
                    r#"{"jsonrpc":"2.0","id":1,"result":{"isError":false,"structuredContent":{"instances":["#,
                );
                let row = r#"{"state":"CLOSED","profile":"todo","app_id":"app_00000000000000000000000000000003"}"#;
                while broad.len() <= MAX_REPLY_BYTES as usize {
                    broad.push_str(row);
                    broad.push(',');
                }
                broad.pop();
                writeln!(output, "{broad}]}}}}}}").unwrap();
            } else if case == "scope" {
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":false,"structuredContent":{{"instances":[{{"state":"READY","profile":"todo","share_mode":"read","app_id":"app_00000000000000000000000000000002","pid":42}}]}}}}}}"#
                )
                .unwrap();
            } else {
                assert!(scoped);
                let code = if case == "legacy" {
                    "INVALID_ARGUMENT"
                } else {
                    "COORDINATION_UNAVAILABLE"
                };
                writeln!(
                    output,
                    r#"{{"jsonrpc":"2.0","id":1,"result":{{"isError":true,"structuredContent":{{"code":"{code}"}}}}}}"#
                )
                .unwrap();
                output.flush().unwrap();
                if case == "legacy" {
                    request.clear();
                    io::stdin().read_line(&mut request).unwrap();
                    let parsed = JsonValue::deserialize_json_strict(request.trim_end()).unwrap();
                    let params = parsed.get("params").unwrap();
                    assert_eq!(
                        params.get("name").and_then(JsonValue::as_str),
                        Some("mss_list_instances")
                    );
                    assert_eq!(
                        params.get("arguments").unwrap().as_object().unwrap().len(),
                        0
                    );
                    writeln!(
                        output,
                        r#"{{"jsonrpc":"2.0","id":2,"result":{{"isError":false,"structuredContent":{{"instances":[{{"state":"CLOSED","profile":"todo","share_mode":"read","app_id":"app_00000000000000000000000000000003","pid":43}},{{"state":"READY","profile":"todo","share_mode":"read","app_id":"app_00000000000000000000000000000002","pid":42}}]}}}}}}"#
                    )
                    .unwrap();
                }
            }
            output.flush().unwrap();
        } else if mode == "normal" {
            let mut output = io::stdout().lock();
            writeln!(
                output,
                r#"{{"jsonrpc":"2.0","id":1,"result":{{"confirmed":true}}}}"#
            )
            .unwrap();
            output.flush().unwrap();
        }
        assert_eq!(io::stdin().read_line(&mut request).unwrap(), 0, "no replay");
        if mode == "late" {
            let mut output = io::stdout().lock();
            writeln!(output, "late result").unwrap();
            output.flush().unwrap();
        }
        if mode == "recording-and-router-shutdown" {
            assert!(
                wait_for_shutdown_marker(Path::new("recording-started")),
                "recording finalization did not start while the router was alive"
            );
        }
        if matches!(
            mode.as_str(),
            "large-after-eof" | "recording-and-router-shutdown"
        ) {
            let mut output = io::stdout().lock();
            for _ in 0..32 {
                output.write_all(&[b'x'; 8192]).unwrap();
            }
            output.flush().unwrap();
        }
        if mode == "recording-and-router-shutdown" {
            fs::write("router-flushed", []).unwrap();
        }
        // Exit directly after the protocol fixture assertions.
        std::process::exit(0);
    }

    // Rust's own harness emits a few lines before entering a test. Ignore those lines only
    // in this fixture. It launches no production router, app, window, or model.
    struct FixtureOutput {
        pipe: BufReader<std::process::ChildStdout>,
        prepared: bool,
    }

    impl Read for FixtureOutput {
        fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
            if !self.prepared {
                loop {
                    let mut line = String::new();
                    if self.pipe.read_line(&mut line)? == 0 {
                        return Ok(0);
                    }
                    if line.trim_end() == "MSS_FIXTURE_READY" {
                        self.prepared = true;
                        break;
                    }
                }
            }
            self.pipe.read(out)
        }
    }

    fn connect(child: &mut Child) -> Stdio {
        let input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let mut cancellation = PipeCancellation::for_child(&input, &output).unwrap();
        Stdio::open(
            input,
            FixtureOutput {
                pipe: BufReader::new(output),
                prepared: false,
            },
            &mut cancellation,
        )
        .unwrap()
    }

    fn kill_fixture(child: &mut Child) -> ExitStatus {
        // Tear down only the intentional, handle-owned stand-in process.
        if child.try_wait().unwrap().is_none() {
            child.kill().unwrap();
        }
        child.wait().unwrap()
    }

    #[test]
    fn preview_can_recover_only_after_an_exact_read_only_refusal() {
        for (code, mapped, recoverable) in [
            ("CAPTURE_UNVERIFIED", false, true),
            ("STALE_GEOMETRY", false, false),
            ("STALE_GEOMETRY", true, true),
            ("IDENTITY_UNVERIFIED", false, false),
            ("IDENTITY_UNVERIFIED", true, false),
            ("TRANSPORT_LOST", false, false),
        ] {
            let suffix = if mapped { ":mapped" } else { "" };
            let mut child = fixture(&format!("preview-response:{code}{suffix}"));
            let stdio = connect(&mut child);
            let mut peer = Peer {
                child,
                stdio,
                stopping: Arc::new(AtomicBool::new(false)),
                deadline: Instant::now() + Duration::from_secs(2),
                failure: None,
                sequence: 0,
                retained_grab_metadata_only: false,
                frame_sequence_supported: false,
                recording_root: PathBuf::new(),
                recordings: HashMap::new(),
            };
            let reply = peer.perform(
                0,
                Job::Preview {
                    session: owned_session_fixture(),
                    previous_sha256: None,
                    previous_resize: mapped.then_some((
                        ResizeGeometry {
                            requested: [800, 600],
                            layout: [800.0, 600.0],
                            dpi: 1.0,
                        },
                        [800, 600],
                    )),
                },
            );
            let stopped = peer.stdio.stop(Instant::now() + Duration::from_secs(1));
            let exited = confirm_router_exit(
                &mut peer.child,
                Instant::now() + Duration::from_secs(2),
                Some(&mut peer.stdio),
            );
            if exited.is_err() {
                kill_fixture(&mut peer.child);
            }
            assert!(stopped);
            assert!(exited.is_ok(), "{exited:?}");
            if recoverable {
                assert!(matches!(
                    reply,
                    Ok(Reply::PreviewUnavailable { code: received, previous_resize: None, recording: None })
                        if received == code
                ));
            } else {
                assert!(
                    matches!(reply, Ok(Reply::SessionError { error, .. }) if error == format!("MSS · {code}"))
                );
            }
        }
    }

    fn assert_unknown_status_fences_mutation(
        tool: &str,
        mutate: impl FnOnce(&mut Peer, &Session) -> Option<String>,
    ) {
        let session = owned_session_fixture();
        let (error, sequence, observed, neighbor, lost) =
            with_pipe_fixture(&format!("unknown-shared-status:{tool}"), |peer| {
                let error = mutate(peer, &session);
                let sequence = peer.sequence;
                let observed = peer.tool("mss_status", &app_argument(&session.id));
                let neighbor = peer.tool(
                    "mss_status",
                    &app_argument("app_00000000000000000000000000000002"),
                );
                (error, sequence, observed, neighbor, peer.failure.is_some())
            });
        assert_eq!(sequence, 1, "{tool} was sent after the unresolved status");
        assert!(
            error.as_deref().is_some_and(is_outcome_unknown),
            "{error:?}"
        );
        assert_eq!(
            observed.unwrap().get("state").and_then(JsonValue::as_str),
            Some("OUTCOME_UNKNOWN")
        );
        assert_eq!(
            neighbor.unwrap().get("state").and_then(JsonValue::as_str),
            Some("READY")
        );
        assert!(!lost);
    }

    #[test]
    fn unknown_shared_status_fences_resize_without_losing_reads() {
        assert_unknown_status_fences_mutation("mss_resize", |peer, session| {
            match peer.resize(session, [800, 600]) {
                Ok(Reply::ResizeReadbackUnavailable {
                    session: target,
                    error,
                    ..
                }) if target == *session => Some(error),
                _ => None,
            }
        });
    }

    #[test]
    fn prior_unknown_resize_recovers_only_with_explicit_passive_observation() {
        let images = super::frame_tests::Fixture::new();
        images.capture("fresh.png", images.0.pid);
        let (refusal, passive_frame) = with_pipe_fixture(
            &format!(
                "unknown-shared-status:mss_resize:{}",
                images.0.artifacts.display()
            ),
            |peer| {
                let refusal = peer.perform(
                    0,
                    Job::Resize {
                        session: images.0.clone(),
                        size: [800, 600],
                    },
                );
                assert_eq!(peer.sequence, 1, "no resize after the initial status");
                let observed = peer
                    .tool("mss_status", &app_argument(&images.0.id))
                    .unwrap();
                assert_eq!(
                    observed.get("state").and_then(JsonValue::as_str),
                    Some("OUTCOME_UNKNOWN")
                );
                let passive_frame = peer.perform(
                    0,
                    Job::Preview {
                        session: images.0.clone(),
                        previous_sha256: None,
                        previous_resize: None,
                    },
                );
                let neighbor = peer
                    .tool(
                        "mss_status",
                        &app_argument("app_00000000000000000000000000000002"),
                    )
                    .unwrap();
                assert_eq!(
                    neighbor.get("state").and_then(JsonValue::as_str),
                    Some("READY")
                );
                assert_eq!(peer.sequence, 4);
                assert!(peer.failure.is_none());
                (refusal.unwrap(), passive_frame.unwrap())
            },
        );
        crate::tests::assert_prior_unknown_has_explicit_passive_recovery(
            images.0.clone(),
            refusal,
            passive_frame,
        );
    }

    #[test]
    fn unknown_shared_status_fences_input_without_losing_reads() {
        assert_unknown_status_fences_mutation("mss_ui_key", |peer, session| {
            peer.input(
                session,
                InputGeometry {
                    resize: ResizeGeometry {
                        requested: [800, 600],
                        layout: [800.0, 600.0],
                        dpi: 1.0,
                    },
                    pixels: [800, 600],
                },
                FrameSequence::Legacy,
                "mss_ui_key",
                r#""k":"Return""#,
            )
            .map_err(ToolCallError::message)
            .err()
        });
    }

    #[test]
    fn resize_control_refusal_keeps_participant_preview_without_replay() {
        for (case, owner, expected_error) in [
            ("direct", false, None),
            ("preflight", false, None),
            ("cancelled", false, None),
            ("direct", true, Some("CONTROL_REQUIRED")),
            ("unknown", false, Some("OUTCOME_UNKNOWN")),
            ("inconsistent", false, Some("CANCELLED")),
            ("revoked", false, Some("NOT_ATTACHED")),
        ] {
            let mut child = fixture(&format!("resize-response:{case}"));
            let stdio = connect(&mut child);
            let mut peer = Peer {
                child,
                stdio,
                stopping: Arc::new(AtomicBool::new(false)),
                deadline: Instant::now() + Duration::from_secs(2),
                failure: None,
                sequence: 0,
                retained_grab_metadata_only: false,
                frame_sequence_supported: false,
                recording_root: PathBuf::new(),
                recordings: HashMap::new(),
            };
            let mut session = owned_session_fixture();
            session.owner = owner;
            let reply = peer.perform(
                0,
                Job::Resize {
                    session,
                    size: [800, 600],
                },
            );
            let stopped = peer.stdio.stop(Instant::now() + Duration::from_secs(1));
            let exited = confirm_router_exit(
                &mut peer.child,
                Instant::now() + Duration::from_secs(2),
                Some(&mut peer.stdio),
            );
            if exited.is_err() {
                kill_fixture(&mut peer.child);
            }
            assert!(stopped);
            assert!(exited.is_ok(), "{exited:?}");
            if let Some(code) = expected_error {
                assert!(
                    matches!(reply, Ok(Reply::SessionError { error, .. }) if error == format!("MSS · {code}")),
                    "{case}"
                );
            } else {
                assert!(
                    matches!(
                        reply,
                        Ok(Reply::PreviewDowngraded {
                            frame: None,
                            resize_allowed: false,
                            ..
                        })
                    ),
                    "{case}"
                );
            }
        }
    }

    #[test]
    fn verified_participant_resize_keeps_pixels_and_applies_current_rights() {
        let images = super::frame_tests::Fixture::new();
        let mut session = images.0.clone();
        session.owner = false;
        for (code, resize_allowed, control_allowed) in [
            ("RESIZED", Some(false), Some(false)),
            ("UNCHANGED", Some(true), Some(false)),
            ("RESIZED", None, None),
        ] {
            let mut metadata = images.capture("resize.png", session.pid);
            super::frame_tests::add_resize_status(&mut metadata, &session, [1.0, 1.0], 1.0);
            let fields = metadata.as_object_mut().unwrap();
            fields.insert("code".into(), code.into());
            fields.insert("operation_sequence".into(), JsonValue::U64(9));
            if let Some(allowed) = resize_allowed {
                fields.insert("human_view_resize".into(), JsonValue::Bool(allowed));
            }
            if let Some(allowed) = control_allowed {
                fields.insert("human_view_control".into(), JsonValue::Bool(allowed));
            }
            fs::write(
                session.artifacts.join("resize-response.json"),
                metadata.serialize_json(),
            )
            .unwrap();

            let (reply, neighbor) = with_pipe_fixture(
                &format!("resize-verified:{}", session.artifacts.display()),
                |peer| {
                    peer.frame_sequence_supported = true;
                    let result = peer.perform(
                        0,
                        Job::Resize {
                            session: session.clone(),
                            size: [1, 1],
                        },
                    );
                    let neighbor = peer.tool(
                        "mss_status",
                        &app_argument("app_00000000000000000000000000000002"),
                    );
                    (result, neighbor)
                },
            );
            assert!(matches!(neighbor, Ok(status)
                if status.get("state").and_then(JsonValue::as_str) == Some("READY")));
            match (resize_allowed, reply) {
                (
                    Some(expected),
                    Ok(Reply::PreviewDowngraded {
                        frame: Some((frame, image)),
                        resize_allowed,
                        verified_resize: true,
                        recording: None,
                    }),
                ) => {
                    assert_eq!(resize_allowed, expected);
                    assert_eq!(frame.resize.is_some(), expected);
                    assert_eq!(frame.sequence, FrameSequence::Observed(9));
                    assert_eq!((image.width, image.height), (1, 1));
                    assert_eq!(
                        frame.sha256,
                        metadata.get("sha256").unwrap().as_str().unwrap()
                    );
                }
                (None, Ok(Reply::Frame(frame, _))) => {
                    assert!(frame.resize.is_some());
                    assert_eq!(frame.sequence, FrameSequence::Observed(9));
                }
                _ => panic!("{code} did not apply capability decrease {resize_allowed:?}"),
            }
        }
    }

    #[test]
    fn compact_resize_storage_refusal_preserves_recording_and_neighbor() {
        let files = recording::tests::Fixture::new();
        let neighbor = "app_00000000000000000000000000000002";
        for (case, code, owner) in [
            ("storage-pressure", "STORAGE_PRESSURE", true),
            ("storage-quota-exhausted", "STORAGE_QUOTA_EXHAUSTED", true),
            (
                "storage-quota-unverified",
                "STORAGE_QUOTA_UNVERIFIED",
                false,
            ),
            ("storage-unverified", "STORAGE_UNVERIFIED", false),
        ] {
            let mut session = owned_session_fixture();
            session.owner = owner;
            let recording = files.recording();
            let journal = recording.directory.join("actions.jsonl");
            let before = fs::read(&journal).unwrap();
            let (result, active, status, failure) =
                with_pipe_fixture(&format!("resize-response:{case}"), |peer| {
                    peer.recordings.insert(0, (session.id.clone(), recording));
                    let result = peer.perform(
                        0,
                        Job::Resize {
                            session: session.clone(),
                            size: [800, 600],
                        },
                    );
                    let active = peer.active_recording(0, &session);
                    let status = peer.tool("mss_status", &app_argument(neighbor));
                    (result, active, status, peer.failure.take())
                });
            assert!(active, "{case} finalized the active recording");
            assert_eq!(fs::read(journal).unwrap(), before);
            assert!(matches!(status, Ok(status)
                if status.get("state").and_then(JsonValue::as_str) == Some("READY")));
            assert!(failure.is_none(), "{failure:?}");
            assert!(
                matches!(result, Ok(Reply::ResizeStorageRefused {
                session: target, requested: [800, 600], code: reported
            }) if target == session && reported == code),
                "{case}"
            );
        }
    }

    #[test]
    fn compact_resize_storage_refusal_requires_a_consistent_fifo_receipt() {
        let neighbor = "app_00000000000000000000000000000002";
        for case in [
            "storage-unjournaled",
            "storage-unknown",
            "storage-bad-id",
            "storage-float-sequence",
            "storage-mismatched-code",
        ] {
            let (result, status, failure) =
                with_pipe_fixture(&format!("resize-response:{case}"), |peer| {
                    let result = peer.perform(
                        0,
                        Job::Resize {
                            session: owned_session_fixture(),
                            size: [800, 600],
                        },
                    );
                    let status = peer.tool("mss_status", &app_argument(neighbor));
                    (result, status, peer.failure.take())
                });
            assert!(
                matches!(result, Ok(Reply::SessionError { error, .. })
                if is_outcome_unknown(&error)),
                "{case}"
            );
            assert!(matches!(status, Ok(status)
                if status.get("state").and_then(JsonValue::as_str) == Some("READY")));
            assert!(failure.is_none(), "{failure:?}");
        }
    }

    #[test]
    fn failed_resize_verification_retains_dispatched_outcome_without_replay() {
        let neighbor = "app_00000000000000000000000000000002";
        for (case, reason, dispatched) in [
            ("resized-wrong-window", "WINDOW_UNVERIFIED", true),
            ("resized-bad-geometry", "STALE_GEOMETRY", true),
            ("unchanged-bad-geometry", "STALE_GEOMETRY", false),
        ] {
            let (result, observed, failure) =
                with_pipe_fixture(&format!("resize-response:{case}"), |peer| {
                    let result = peer.perform(
                        0,
                        Job::Resize {
                            session: owned_session_fixture(),
                            size: [800, 600],
                        },
                    );
                    let observed = peer.tool("mss_status", &app_argument(neighbor));
                    (result, observed, peer.failure.clone())
                });
            let Ok(Reply::SessionError { error, .. }) = result else {
                panic!("{case}: no scoped session error");
            };
            assert!(error.contains(reason), "{case}: {error}");
            assert_eq!(is_outcome_unknown(&error), dispatched, "{case}: {error}");
            assert_eq!(failure, None, "{case}");
            assert_eq!(
                observed.unwrap().get("state").and_then(JsonValue::as_str),
                Some("READY"),
                "{case}"
            );
        }
    }

    #[test]
    fn contradictory_resize_native_ack_is_unresolved_without_replay() {
        for (code, acknowledgement) in [
            ("RESIZED", r#"{"resize":[2,1]}"#),
            ("UNCHANGED", r#"{"resize":[1,1]}"#),
        ] {
            let images = super::frame_tests::Fixture::new();
            let mut response = images.capture("resize.png", images.0.pid);
            super::frame_tests::add_resize_status(&mut response, &images.0, [1.0, 1.0], 1.0);
            let fields = response.as_object_mut().unwrap();
            fields.insert("code".into(), code.into());
            fields.insert(
                "native_ack".into(),
                JsonValue::deserialize_json_strict(acknowledgement).unwrap(),
            );
            fs::write(
                images.0.artifacts.join("resize-response.json"),
                response.serialize_json(),
            )
            .unwrap();
            let (reply, neighbor, failure) = with_pipe_fixture(
                &format!("resize-verified:{}", images.0.artifacts.display()),
                |peer| {
                    let reply = peer.perform(
                        0,
                        Job::Resize {
                            session: images.0.clone(),
                            size: [1, 1],
                        },
                    );
                    assert_eq!(peer.sequence, 2, "{code}");
                    let neighbor = peer.tool(
                        "mss_status",
                        &app_argument("app_00000000000000000000000000000002"),
                    );
                    (reply, neighbor, peer.failure.clone())
                },
            );
            assert_eq!(failure, None);
            assert_eq!(
                neighbor.unwrap().get("state").and_then(JsonValue::as_str),
                Some("READY")
            );
            assert!(
                matches!(reply, Ok(Reply::SessionError { error, .. })
                    if is_outcome_unknown(&error) && error.contains("acknowledgement")),
                "{code}: contradictory native acknowledgement was accepted"
            );
        }
    }

    #[test]
    fn resize_readback_observes_one_scoped_frame_without_replaying_resize() {
        let images = super::frame_tests::Fixture::new();
        let failed = images.undecodable_resize();
        fs::write(
            images.0.artifacts.join("resize-response.json"),
            failed.serialize_json(),
        )
        .unwrap();
        images.capture("fresh.png", images.0.pid);
        let (failure, readback, neighbor, channel) = with_pipe_fixture(
            &format!("resize-readback:{}", images.0.artifacts.display()),
            |peer| {
                let failure = peer.perform(
                    0,
                    Job::Resize {
                        session: images.0.clone(),
                        size: [1, 1],
                    },
                );
                let readback = peer.perform(
                    0,
                    Job::Preview {
                        session: images.0.clone(),
                        previous_sha256: None,
                        previous_resize: None,
                    },
                );
                let neighbor = peer.tool(
                    "mss_status",
                    &app_argument("app_00000000000000000000000000000002"),
                );
                (failure, readback, neighbor, peer.failure.clone())
            },
        );
        assert!(matches!(
            failure,
            Ok(Reply::ResizeReadbackUnavailable { session, error, .. })
                if session == images.0 && is_outcome_unknown(&error)
        ));
        assert!(matches!(
            readback,
            Ok(Reply::Frame(frame, _)) if frame.resize.is_none() && frame.pixels == [1, 1]
        ));
        assert_eq!(
            neighbor.unwrap().get("state").and_then(JsonValue::as_str),
            Some("READY")
        );
        assert_eq!(channel, None);
    }

    #[test]
    fn recording_screenshot_write_fault_reports_exact_inactive_state() {
        let fixture = recording::tests::Fixture::new();
        let session = owned_session_fixture();
        let mut entry = (session.id.clone(), fixture.recording_with_read_only_log());
        let before_append = entry.1.screenshot(&[]).unwrap_err();
        assert!(entry.1.active, "{before_append}");
        let png = fs::read(entry.1.directory.join("screenshot-before.png")).unwrap();
        let error = entry.1.screenshot(&png).unwrap_err();
        assert!(error.contains("Write recording event"));
        assert!(!entry.1.active);
        let failure = RecordingFailure::after_request(error, Some(&session), Some(&entry));
        assert_eq!(failure.active, Some(false));
        assert!(failure.message.contains("Write recording event"));
        assert_eq!(
            entry.1.export("", ExportOptions::default()).unwrap_err(),
            "Finish the recording before exporting"
        );
        assert!(
            recording::tests::log(&entry.1.directory)
                .iter()
                .all(|entry| entry.get("event").and_then(JsonValue::as_str) != Some("finish"))
        );

        let before_failure = (session.id.clone(), fixture.recording());
        let failure =
            RecordingFailure::after_request(before_append, Some(&session), Some(&before_failure));
        assert_eq!(failure.active, Some(true));
        let mut neighbor = session;
        neighbor.id = "app_00000000000000000000000000000002".into();
        let foreign =
            RecordingFailure::after_request("unrelated".into(), Some(&neighbor), Some(&entry));
        assert_eq!(foreign.active, None);
    }

    fn with_attachment_fixture<T>(case: &str, test: impl FnOnce(&mut Peer) -> T) -> T {
        with_pipe_fixture(&format!("attachment-response:{case}"), test)
    }

    fn with_pipe_fixture<T>(case: &str, test: impl FnOnce(&mut Peer) -> T) -> T {
        let mut child = fixture(case);
        let stdio = connect(&mut child);
        let mut peer = Peer {
            child,
            stdio,
            stopping: Arc::new(AtomicBool::new(false)),
            deadline: Instant::now() + Duration::from_secs(2),
            failure: None,
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root: PathBuf::new(),
            recordings: HashMap::new(),
        };
        let result = test(&mut peer);
        let stopped = peer.stdio.stop(Instant::now() + Duration::from_secs(1));
        let exited = confirm_router_exit(
            &mut peer.child,
            Instant::now() + Duration::from_secs(2),
            Some(&mut peer.stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut peer.child);
        }
        assert!(stopped && exited.is_ok(), "{case}: {exited:?}");
        result
    }

    #[test]
    fn retained_screenshot_negotiates_compact_reply_without_replay() {
        let images = super::frame_tests::Fixture::new();
        for case in [
            "legacy",
            "malformed",
            "compact",
            "missing-digest",
            "wrong-digest",
            "oversized",
        ] {
            let mut metadata = images.capture(&format!("{case}.png"), images.0.pid);
            let fields = metadata.as_object_mut().unwrap();
            if matches!(case, "legacy" | "malformed" | "missing-digest") {
                fields.remove("sha256");
            }
            if case == "wrong-digest" {
                fields.insert("sha256".into(), "a".repeat(64).into());
            }
            let mode = format!(
                "retained-grab-response:{case}:{}",
                metadata.serialize_json()
            );
            with_pipe_fixture(&mode, |peer| {
                peer.initialize().unwrap();
                let capture = peer.capture_png(&images.0);
                match case {
                    "missing-digest" => {
                        assert!(capture.unwrap_err().contains("lacks its PNG digest"))
                    }
                    "wrong-digest" => assert!(capture.unwrap_err().contains("digest")),
                    "oversized" => {
                        assert!(capture.is_err());
                        assert!(peer.failure.is_some());
                    }
                    _ => assert_eq!(capture.unwrap(), super::frame_tests::PNG),
                }
                assert_eq!(peer.sequence, 2, "{case}: initialize and one capture");
            });
        }
    }

    #[test]
    fn failed_closed_releases_only_the_exact_owned_session() {
        for case in [
            "graceful",
            "failed",
            "pending",
            "pending-refusal",
            "foreign-pid",
            "wrong-birth",
            "missing-birth",
            "invalid-birth",
            "legacy-birth",
            "malformed",
            "missing-result",
        ] {
            let (reply, neighbor) = with_pipe_fixture(&format!("close-response:{case}"), |peer| {
                let mut session = owned_session_fixture();
                if case == "legacy-birth" {
                    session.birth = None;
                }
                let reply = peer.perform(0, Job::Close(session));
                let neighbor = peer.tool(
                    "mss_status",
                    r#"{"app_id":"app_00000000000000000000000000000002"}"#,
                );
                (reply, neighbor)
            });
            assert_eq!(
                neighbor.unwrap().get("state").and_then(JsonValue::as_str),
                Some("READY"),
                "{case}"
            );
            match (case, reply) {
                ("graceful" | "legacy-birth", Ok(Reply::Disconnected { error: None, .. })) => {}
                (
                    "failed",
                    Ok(Reply::Disconnected {
                        error: Some(error), ..
                    }),
                ) => {
                    assert_eq!(error, FAILED_CLOSED_NOTICE);
                }
                ("pending" | "pending-refusal", Ok(Reply::OwnedCloseUnconfirmed { error, .. })) => {
                    assert_eq!(error, "MSS · CLEANUP_PENDING");
                }
                (
                    "foreign-pid" | "wrong-birth" | "missing-birth" | "invalid-birth" | "malformed"
                    | "missing-result",
                    Ok(Reply::OwnedCloseUnconfirmed { error, .. }),
                ) => {
                    assert!(is_outcome_unknown(&error), "{case}");
                }
                _ => panic!("incorrect close outcome for {case}"),
            }
        }
    }

    #[test]
    fn failed_owned_launch_retains_cleanup_identity_and_neighbor() {
        let (reply, next) = with_pipe_fixture("launch-cleanup:initial", |peer| {
            let reply = peer.perform(0, Job::Launch("todo"));
            let next = peer.tool(
                "mss_status",
                &app_argument("app_00000000000000000000000000000002"),
            );
            (reply, next)
        });
        assert_eq!(
            next.unwrap().get("state").and_then(JsonValue::as_str),
            Some("READY")
        );
        assert!(matches!(
            reply, Ok(Reply::OwnedLaunchCleanupPending(pending))
                if pending.id == owned_session_fixture().id && pending.profile == "todo"
                    && pending.pid.is_none() && pending.birth.is_none()
        ));
    }

    #[test]
    fn failed_owned_launch_recheck_only_settles_exact_verified_proof() {
        for case in [
            "terminal",
            "wrong-birth",
            "wrong-app",
            "wrong-profile",
            "unpublished",
            "pending",
            "bad-initial",
            "not-error",
            "lost",
        ] {
            let result = with_pipe_fixture(&format!("launch-recheck:{case}"), |peer| {
                let reply = peer.perform(0, Job::Launch("todo"));
                let pending = match reply {
                    Ok(Reply::OwnedLaunchCleanupPending(pending)) => Some(pending),
                    Ok(Reply::OwnedCloseCheckUnverified(error))
                        if matches!(case, "bad-initial" | "not-error")
                            && is_outcome_unknown(&error) =>
                    {
                        None
                    }
                    _ => panic!("incorrect launch disposition: {case}"),
                };
                let reply = pending.map(|pending| {
                    assert_eq!(pending.id, owned_session_fixture().id);
                    assert_eq!(pending.profile, "todo");
                    let job = Job::RecheckOwnedLaunch(pending);
                    assert!(job.requires_existing_connection());
                    peer.perform(0, job).unwrap()
                });
                if case != "lost" {
                    let neighbor = peer
                        .tool(
                            "mss_status",
                            &app_argument("app_00000000000000000000000000000002"),
                        )
                        .unwrap();
                    assert_eq!(
                        neighbor.get("state").and_then(JsonValue::as_str),
                        Some("READY")
                    );
                }
                reply
            });
            match (case, result) {
                ("bad-initial" | "not-error", None) => {}
                (
                    "terminal",
                    Some(Reply::OwnedLaunchCleanupSettled {
                        launch,
                        error: Some(error),
                    }),
                ) => {
                    assert_eq!(launch.id, owned_session_fixture().id);
                    assert_eq!(error, FAILED_CLOSED_NOTICE);
                }
                ("pending", Some(Reply::OwnedCloseUnconfirmed { error, .. })) => {
                    assert!(error.contains("CLEANUP_PENDING"));
                }
                (_, Some(Reply::OwnedCloseCheckUnverified(error))) => {
                    assert!(
                        case == "lost" || is_outcome_unknown(&error),
                        "{case}: {error}"
                    );
                }
                _ => panic!("incorrect recheck disposition: {case}"),
            }
        }
    }

    #[test]
    fn ready_launch_retains_identity_when_status_connection_is_lost() {
        for (case, expected_sequence) in [("status", 2), ("rollback", 3), ("non-owner", 2)] {
            let (result, failure, sequence) =
                with_pipe_fixture(&format!("ready-launch-loss:{case}"), |peer| {
                    let result = peer.launch("todo");
                    (result, peer.failure.clone(), peer.sequence)
                });
            assert_eq!(
                sequence, expected_sequence,
                "{case}: no request may be repeated"
            );
            let failure = failure.unwrap();
            match result {
                Ok(Reply::OwnedLaunchCleanupUnverified { launch, error })
                    if case != "non-owner" =>
                {
                    let expected = owned_session_fixture();
                    assert_eq!(launch.id, expected.id);
                    assert_eq!(launch.profile, "todo");
                    assert_eq!(launch.pid, Some(expected.pid));
                    assert_eq!(launch.birth, expected.birth);
                    assert!(is_outcome_unknown(&error), "{error}");
                    assert!(error.contains(&failure), "{error}");
                    assert_eq!(is_outcome_unknown(&failure), case == "rollback");
                }
                Ok(Reply::OwnedCloseCheckUnverified(error)) if case == "non-owner" => {
                    assert!(is_outcome_unknown(&error), "{error}");
                }
                _ => panic!("{case}: incorrect retention after losing the original connection"),
            }
        }
    }

    #[test]
    fn launch_rollback_requires_the_known_birth_before_accepting_close() {
        for (case, uncertain) in [
            ("graceful", false),
            ("legacy-birth", false),
            ("wrong-birth", true),
            ("missing-birth", true),
            ("invalid-birth", true),
        ] {
            let result = with_pipe_fixture(&format!("close-response:rollback:{case}"), |peer| {
                peer.perform(0, Job::Launch("todo"))
            });
            let error = result.err().expect("the fixture must fail launch");
            assert!(
                error.contains("App ID or profile does not match this tab"),
                "{error}"
            );
            assert_eq!(is_outcome_unknown(&error), uncertain, "{case}: {error}");
        }
    }

    #[test]
    fn owner_close_recheck_requires_exact_published_proof_and_preserves_neighbor() {
        for case in [
            "closed",
            "failed",
            "pending",
            "bad-pending",
            "coordination-pending",
            "legacy",
            "unpublished",
            "birth",
            "missing-birth",
            "pid",
            "app",
            "flag",
            "unavailable",
            "archive",
        ] {
            let (result, neighbor) =
                with_pipe_fixture(&format!("owner-recheck-response:{case}"), |peer| {
                    let result = peer.perform(0, Job::RecheckOwnedClose(owned_session_fixture()));
                    assert_eq!(peer.sequence, 1, "{case}");
                    let neighbor = peer.tool(
                        "mss_status",
                        r#"{"app_id":"app_00000000000000000000000000000002"}"#,
                    );
                    (result, neighbor)
                });
            assert_eq!(
                neighbor.unwrap().get("state").and_then(JsonValue::as_str),
                Some("READY"),
                "{case}"
            );
            match (case, result.unwrap()) {
                (
                    "closed",
                    Reply::Disconnected {
                        error: None,
                        recording: None,
                    },
                ) => {}
                (
                    "failed",
                    Reply::Disconnected {
                        error: Some(error),
                        recording: None,
                    },
                ) => {
                    assert_eq!(error, FAILED_CLOSED_NOTICE);
                }
                (
                    "pending" | "coordination-pending",
                    Reply::OwnedCloseUnconfirmed {
                        error,
                        recording: None,
                    },
                ) => {
                    assert_eq!(error, "MSS · CLEANUP_PENDING");
                }
                ("unavailable", Reply::OwnedCloseCheckUnverified(error)) => {
                    assert_eq!(error, "MSS · UNKNOWN_APP");
                }
                (_, Reply::OwnedCloseCheckUnverified(error))
                    if !matches!(
                        case,
                        "closed" | "failed" | "pending" | "coordination-pending"
                    ) =>
                {
                    assert!(is_outcome_unknown(&error), "{case}: {error}");
                }
                _ => panic!("unexpected closure receipt for {case}"),
            }
        }
    }

    #[test]
    fn discovery_uses_ready_scope_to_avoid_oversized_history() {
        let (result, failure, sequence) = with_pipe_fixture("discovery:scope", |peer| {
            let result = peer.discover(Some("todo"));
            (result, peer.failure.clone(), peer.sequence)
        });
        assert_eq!(
            result.unwrap(),
            vec![("app_00000000000000000000000000000002".into(), 42)]
        );
        assert_eq!(failure, None);
        assert_eq!(sequence, 1);
    }

    #[test]
    fn discovery_falls_back_once_only_for_a_legacy_argument_refusal() {
        let (result, failure, sequence) = with_pipe_fixture("discovery:legacy", |peer| {
            let result = peer.discover(Some("todo"));
            (result, peer.failure.clone(), peer.sequence)
        });
        assert_eq!(
            result.unwrap(),
            vec![("app_00000000000000000000000000000002".into(), 42)]
        );
        assert_eq!(failure, None);
        assert_eq!(sequence, 2);

        let (result, sequence) = with_pipe_fixture("discovery:refused", |peer| {
            let result = peer.discover(None);
            (result, peer.sequence)
        });
        assert_eq!(result.unwrap_err(), "MSS · COORDINATION_UNAVAILABLE");
        assert_eq!(sequence, 1);
    }

    #[test]
    fn owner_close_recheck_lost_reply_leaves_publication_unknown() {
        with_pipe_fixture("early-exit", |peer| {
            let reply = peer.perform(0, Job::RecheckOwnedClose(owned_session_fixture()));
            assert!(
                matches!(reply, Ok(Reply::OwnedCloseCheckUnverified(error)) if is_outcome_unknown(&error))
            );
            assert_eq!(peer.sequence, 1);
            assert!(peer.failure.as_deref().is_some_and(is_outcome_unknown));
        });
    }

    #[test]
    fn owner_close_recheck_refuses_participant_without_requesting_cleanup() {
        with_pipe_fixture("normal", |peer| {
            let mut participant = owned_session_fixture();
            participant.owner = false;
            assert!(matches!(
                peer.perform(0, Job::RecheckOwnedClose(participant)),
                Ok(Reply::OwnedCloseCheckUnverified(error)) if error == "MSS · OWNER_REQUIRED"
            ));
            assert_eq!(peer.sequence, 0);
            assert!(
                peer.request_bounded("ping", "{}", MAX_REPLY_BYTES, false)
                    .is_ok()
            );
        });
    }

    #[test]
    fn failed_attach_retains_exact_cleanup_identity_without_automatic_detach() {
        let id = owned_session_fixture().id;
        let (reply, sequence) = with_attachment_fixture("pending", |peer| {
            let reply = peer.perform(
                0,
                Job::Attach {
                    id: id.clone(),
                    profile: None,
                },
            );
            (reply, peer.sequence)
        });
        assert_eq!(sequence, 1);
        assert!(
            matches!(reply, Ok(Reply::AttachmentCleanupPending { id: target, recording: None }) if target == id)
        );
    }

    fn verify_recorded_lifecycle_precedes_optional_evidence(close: bool) {
        let fixture = recording::tests::Fixture::new();
        let recording = fixture.recording();
        let directory = recording.directory.clone();
        let journal = directory.join("actions.jsonl");
        let prior = fs::read_to_string(&journal).unwrap();
        let mut session = owned_session_fixture();
        session.owner = close;
        let mode = if close {
            "recording-disconnect:close"
        } else {
            "recording-disconnect:detach"
        };
        let (reply, neighbor, sequence, failure) = with_pipe_fixture(mode, |peer| {
            peer.recordings.insert(0, (session.id.clone(), recording));
            let reply = peer.disconnect(0, &session, close);
            let neighbor = peer.tool(
                "mss_status",
                &app_argument("app_00000000000000000000000000000002"),
            );
            (reply, neighbor, peer.sequence, peer.failure.take())
        });
        let Reply::Disconnected {
            recording: Some(status),
            error: None,
        } = reply
        else {
            panic!("lifecycle did not complete, sequence={sequence}, failure={failure:?}");
        };
        assert_eq!(sequence, 2);
        assert!(failure.is_none());
        assert_eq!(
            neighbor.unwrap().get("state").and_then(JsonValue::as_str),
            Some("READY")
        );
        assert!(!status.active);
        assert_eq!(
            status.recording_directory.as_deref(),
            Some(directory.as_path())
        );
        let updated = fs::read_to_string(journal).unwrap();
        assert!(updated.starts_with(&prior));
        let terminal: Vec<_> = updated[prior.len()..].lines().collect();
        assert_eq!(terminal.len(), 1);
        let entry = JsonValue::deserialize_json_strict(terminal[0]).unwrap();
        let reason = if close { "APP_CLOSED" } else { "VIEW_DETACHED" };
        assert_eq!(
            entry.get("event").and_then(JsonValue::as_str),
            Some("finish")
        );
        assert_eq!(
            entry.get("reason").and_then(JsonValue::as_str),
            Some(reason)
        );
        assert_eq!(
            entry.get("error_count").and_then(JsonValue::as_u64),
            Some(1)
        );
        assert!(!directory.join("screenshot-after.png").exists());
        assert!(!directory.join("ui-after.json").exists());
    }

    #[test]
    fn recorded_lifecycle_close_precedes_optional_evidence() {
        verify_recorded_lifecycle_precedes_optional_evidence(true);
    }

    #[test]
    fn recorded_lifecycle_detach_precedes_optional_evidence() {
        verify_recorded_lifecycle_precedes_optional_evidence(false);
    }

    #[test]
    fn recorded_lifecycle_lost_close_stays_unknown_without_replay() {
        let fixture = recording::tests::Fixture::new();
        let recording = fixture.recording();
        let directory = recording.directory.clone();
        let session = owned_session_fixture();
        let (reply, sequence) = with_pipe_fixture("recording-disconnect:lost-close", |peer| {
            peer.recordings.insert(0, (session.id.clone(), recording));
            let reply = peer.disconnect(0, &session, true);
            (reply, peer.sequence)
        });
        assert_eq!(sequence, 1);
        let Reply::OwnedCloseUnconfirmed {
            error,
            recording: Some(status),
        } = reply
        else {
            panic!("the lost close must stay unconfirmed");
        };
        assert!(is_outcome_unknown(&error), "{error}");
        assert!(!status.active);
        let log = recording::tests::log(&directory);
        let finish = log.last().unwrap();
        assert_eq!(
            finish.get("reason").and_then(JsonValue::as_str),
            Some("DISCONNECT_UNVERIFIED")
        );
        assert_eq!(
            finish.get("error_count").and_then(JsonValue::as_u64),
            Some(2)
        );
        let errors = finish.get("errors").and_then(JsonValue::as_array).unwrap();
        assert!(
            errors
                .iter()
                .any(|value| value.as_str() == Some(error.as_str()))
        );
        assert!(!directory.join("screenshot-after.png").exists());
        assert!(!directory.join("ui-after.json").exists());
    }

    #[test]
    fn pending_participant_detach_keeps_the_transport_available_to_a_neighbor() {
        let mut session = owned_session_fixture();
        session.owner = false;
        let id = session.id.clone();
        let neighbor = "app_00000000000000000000000000000002";
        let (reply, status, sequence, failure) =
            with_pipe_fixture("detach-response:pending", |peer| {
                let reply = peer.perform(0, Job::Detach(session));
                let status = peer.tool("mss_status", &app_argument(neighbor));
                (reply, status, peer.sequence, peer.failure.is_some())
            });
        assert_eq!(sequence, 2);
        assert!(!failure);
        assert_eq!(
            status.unwrap().get("state").and_then(JsonValue::as_str),
            Some("READY"),
        );
        assert!(
            matches!(reply, Ok(Reply::AttachmentCleanupPending { id: target, recording: None }) if target == id)
        );
    }

    #[test]
    fn malformed_attachment_release_does_not_poison_a_neighbor_status() {
        let id = owned_session_fixture().id;
        let neighbor = "app_00000000000000000000000000000002";
        let (next, failure) = with_attachment_fixture("wrong-release-id", |peer| {
            let _ = peer.perform(
                0,
                Job::Attach {
                    id: id.clone(),
                    profile: None,
                },
            );
            let _ = peer.perform(0, Job::RecoverAttachment(id.clone()));
            let next = peer.tool("mss_status", &app_argument(neighbor));
            (next, peer.failure.is_some())
        });
        let next = next.expect("the valid transport should still serve the neighboring app");
        assert_eq!(next.get("state").and_then(JsonValue::as_str), Some("READY"));
        assert!(!failure);
    }

    #[test]
    fn attachment_recovery_accepts_only_exact_detach_confirmation() {
        let id = owned_session_fixture().id;
        for case in [
            "release",
            "still-pending",
            "wrong-release-id",
            "closed-guest",
            "bad-detach-flag",
            "guessed-absence",
        ] {
            let (attach, detach, sequence, failure) = with_attachment_fixture(case, |peer| {
                let attach = peer.perform(
                    0,
                    Job::Attach {
                        id: id.clone(),
                        profile: None,
                    },
                );
                let detach = peer.perform(0, Job::RecoverAttachment(id.clone()));
                (attach, detach, peer.sequence, peer.failure.is_some())
            });
            assert!(
                matches!(attach, Ok(Reply::AttachmentCleanupPending { id: target, recording: None }) if target == id),
                "{case}"
            );
            match case {
                "release" => {
                    assert!(matches!(detach, Ok(Reply::AttachmentReleased(target)) if target == id))
                }
                "still-pending" => assert!(
                    matches!(detach, Ok(Reply::AttachmentCleanupPending { id: target, recording: None }) if target == id)
                ),
                _ => assert!(
                    matches!(detach, Ok(Reply::AttachmentUnverified { id: target, error, .. })
                        if target == id && is_outcome_unknown(&error)),
                    "{case}"
                ),
            }
            assert_eq!(sequence, 2, "{case}");
            assert!(!failure, "{case}");
        }
    }

    #[test]
    fn malformed_or_unrelated_attach_receipt_does_not_authorize_cleanup() {
        let id = owned_session_fixture().id;
        for (case, code) in [
            ("already-attached", "ALREADY_ATTACHED"),
            ("bad-attach-flag", "OUTCOME_UNKNOWN"),
            ("wrong-error-id", "OUTCOME_UNKNOWN"),
            ("wrong-owner", "OUTCOME_UNKNOWN"),
            ("wrong-attach-id", "OUTCOME_UNKNOWN"),
        ] {
            let (reply, sequence) = with_attachment_fixture(case, |peer| {
                let reply = peer.perform(
                    0,
                    Job::Attach {
                        id: id.clone(),
                        profile: None,
                    },
                );
                (reply, peer.sequence)
            });
            if case == "already-attached" {
                assert!(matches!(reply, Err(error) if error == "MSS · ALREADY_ATTACHED"));
            } else {
                assert!(
                    matches!(reply, Ok(Reply::AttachmentUnverified { id: target, error, .. })
                    if target == id && error.starts_with(&format!("MSS · {code}"))),
                    "{case}"
                );
            }
            assert_eq!(sequence, 1);
        }
    }

    #[test]
    fn attachment_rollback_unknown_keeps_the_requested_id_and_the_transport() {
        let id = owned_session_fixture().id;
        let (reply, sequence, failure) = with_attachment_fixture("rollback-unknown", |peer| {
            let reply = peer.perform(
                0,
                Job::Attach {
                    id: id.clone(),
                    profile: None,
                },
            );
            (reply, peer.sequence, peer.failure.is_some())
        });
        assert!(
            matches!(reply, Ok(Reply::AttachmentUnverified { id: target, error, .. })
            if target == id && is_outcome_unknown(&error))
        );
        assert_eq!(sequence, 2);
        assert!(!failure);
    }

    #[test]
    fn attachment_rollback_pending_preserves_the_confirmed_participant_id() {
        let id = owned_session_fixture().id;
        let (reply, sequence) = with_attachment_fixture("rollback-pending", |peer| {
            let reply = peer.perform(
                0,
                Job::Attach {
                    id: id.clone(),
                    profile: None,
                },
            );
            (reply, peer.sequence)
        });
        assert!(
            matches!(reply, Ok(Reply::AttachmentCleanupPending { id: target, recording: None }) if target == id)
        );
        assert_eq!(sequence, 2);
    }

    #[test]
    fn recording_worker_admission_distinguishes_full_and_closed() {
        let (jobs, requests) = mpsc::sync_channel(1);
        let (_results, completions) = mpsc::channel();
        let mut worker = Worker {
            jobs: Some(jobs),
            completions,
            stopping: Arc::new(AtomicBool::new(false)),
            thread: thread::spawn(|| Ok(())),
        };
        let request = || Job::Recording {
            session: None,
            command: RecordingCommand::Stop,
        };
        assert_eq!(worker.send(0, request()), Ok(()));
        assert_eq!(worker.send(1, request()), Err(WorkerSubmitError::Busy));
        drop(requests);
        assert_eq!(worker.send(2, request()), Err(WorkerSubmitError::Closed));
        worker.stop();
        assert_eq!(worker.send(3, request()), Err(WorkerSubmitError::Closed));
        assert!(worker.finish().is_ok());
    }

    #[test]
    fn recording_job_blocked_before_peer_returns_a_typed_refusal() {
        let job = Job::Recording {
            session: Some(owned_session_fixture()),
            command: RecordingCommand::Stop,
        };
        for reason in [
            "MSS · TRANSPORT_LOST · reopen Desktop",
            "MSS · CLEANUP_PENDING · start failed",
        ] {
            assert!(
                matches!(
                    before_peer_error(&job, reason.into()),
                    Ok(Reply::Recording(Err(failure)))
                        if failure.message == format!("MSS · NOT_DISPATCHED · {reason}")
                            && failure.active.is_none()
                ),
                "{reason}"
            );
            assert!(matches!(
                before_peer_error(&Job::Discover(None), reason.into()),
                Err(error) if error == reason
            ));
        }
    }

    #[test]
    fn recording_headroom_refuses_new_artifacts_before_remote_and_allows_stop() {
        const CHILD: &str = "MSS_RECORDING_HEADROOM_TEST_CHILD";
        if env::var_os(CHILD).is_none() {
            let result = Command::new(env::current_exe().unwrap())
                .args([
                    "--exact",
                    "remote_client::stdio_tests::recording_headroom_refuses_new_artifacts_before_remote_and_allows_stop",
                ])
                .env(CHILD, "1")
                .env("MSS_MIN_FREE_BYTES", "9999999999999999999")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "recording fixture failed: {}{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            return;
        }

        let fixture = recording::tests::Fixture::new();
        let recording = fixture.recording();
        let directory = recording.directory.clone();
        let root = directory.parent().unwrap();
        let previous_log = fs::read(directory.join("actions.jsonl")).unwrap();
        let previous_entries = fs::read_dir(&directory).unwrap().count();
        let session = owned_session_fixture();
        let job = |command| Job::Recording {
            session: Some(session.clone()),
            command,
        };
        with_pipe_fixture("recording-headroom", |peer| {
            peer.recording_root = root.to_path_buf();
            for command in [RecordingCommand::Start, RecordingCommand::Screenshot] {
                match peer.perform(0, job(command)) {
                    Ok(Reply::Recording(Err(failure))) => {
                        assert!(
                            failure.message.starts_with("STORAGE_PRESSURE"),
                            "{}",
                            failure.message
                        );
                        assert_eq!(failure.active, None);
                    }
                    _ => panic!("new recording artifact should be refused"),
                }
            }
            assert_eq!(peer.sequence, 0);
            assert_eq!(fs::read_dir(root).unwrap().count(), 1);

            peer.recordings.insert(0, (session.id.clone(), recording));
            match peer.perform(0, job(RecordingCommand::Screenshot)) {
                Ok(Reply::Recording(Err(failure))) => {
                    assert!(
                        failure.message.starts_with("STORAGE_PRESSURE"),
                        "{}",
                        failure.message
                    );
                    assert_eq!(failure.active, Some(true));
                }
                _ => panic!("active recording screenshot should be refused"),
            }
            assert_eq!(peer.sequence, 0);
            assert_eq!(fs::read_dir(&directory).unwrap().count(), previous_entries);
            assert_eq!(
                fs::read(directory.join("actions.jsonl")).unwrap(),
                previous_log
            );

            match peer.perform(0, job(RecordingCommand::Stop)) {
                Ok(Reply::Recording(Ok(status))) => {
                    assert!(!status.active);
                    assert!(status.message.starts_with("Stopped"));
                }
                _ => panic!("an existing recording should still be able to stop"),
            }
            assert_eq!(peer.sequence, 2);
            let log = recording::tests::log(&directory);
            let finish = log.last().unwrap();
            assert_eq!(
                finish.get("event").and_then(JsonValue::as_str),
                Some("finish")
            );
            assert_eq!(
                finish.get("reason").and_then(JsonValue::as_str),
                Some("STOPPED")
            );
        });
    }

    #[test]
    fn raw_participant_control_loss_immediately_keeps_only_passive_viewing() {
        for (case, mouse) in [
            ("control-direct", false),
            ("control-failed", true),
            ("control-cancelled", false),
        ] {
            check_raw_control_response(case, false, mouse, true);
        }
    }

    #[test]
    fn raw_participant_control_loss_requires_the_confirmed_refusal() {
        for (case, owner) in [
            ("control-direct", true),
            ("control-malformed", false),
            ("control-contradictory-ack", false),
            ("control-unknown", false),
        ] {
            check_raw_control_response(case, owner, false, false);
        }
    }

    fn check_raw_control_response(case: &str, owner: bool, mouse: bool, downgraded: bool) {
        let mut session = owned_session_fixture();
        session.owner = owner;
        let tool = if mouse { "mss_ui_mouse" } else { "mss_ui_key" };
        let event = if mouse {
            Input::Click {
                point: DVec2 { x: 10.0, y: 20.0 },
                button: 0,
                modifiers: KeyModifiers::default(),
            }
        } else {
            Input::Key {
                code: "Tab",
                modifiers: KeyModifiers::default(),
            }
        };
        let reply = with_pipe_fixture(&format!("input-response:{tool}:{case}"), |peer| {
            let reply = peer.perform(
                0,
                Job::Input {
                    session: session.clone(),
                    geometry: InputGeometry {
                        resize: ResizeGeometry {
                            requested: [800, 600],
                            layout: [800.0, 600.0],
                            dpi: 1.0,
                        },
                        pixels: [800, 600],
                    },
                    frame_sequence: FrameSequence::Legacy,
                    event,
                },
            );
            assert_eq!(peer.sequence, 2, "{case}");
            let neighbor = peer
                .tool(
                    "mss_status",
                    &app_argument("app_00000000000000000000000000000002"),
                )
                .unwrap();
            assert_eq!(
                neighbor.get("state").and_then(JsonValue::as_str),
                Some("READY")
            );
            assert!(peer.failure.is_none(), "{case}");
            reply.unwrap()
        });
        let expected_code = match case {
            "control-cancelled" => "CANCELLED",
            "control-unknown" => "OUTCOME_UNKNOWN",
            _ => "CONTROL_REQUIRED",
        };
        crate::tests::assert_raw_control_response_in_tab(
            case,
            session,
            reply,
            downgraded,
            expected_code,
        );
    }

    #[test]
    fn human_input_requires_positive_acknowledgement_without_replay() {
        for (case, tool, expected_error, lost) in [
            ("current", "mss_ui_key", None, false),
            ("release", "mss_ui_mouse", None, false),
            ("missing", "mss_ui_key", Some("OUTCOME_UNKNOWN"), true),
            ("boolean", "mss_ui_mouse", Some("OUTCOME_UNKNOWN"), true),
            ("float", "mss_ui_key", Some("OUTCOME_UNKNOWN"), true),
            (
                "unverified-operation",
                "mss_ui_mouse",
                Some("OUTCOME_UNKNOWN"),
                true,
            ),
            (
                "verified-effect",
                "mss_ui_key",
                Some("OUTCOME_UNKNOWN"),
                true,
            ),
            ("refusal", "mss_ui_mouse", Some("CONTROL_REQUIRED"), false),
            (
                "local-geometry",
                "mss_ui_mouse",
                Some("STALE_GEOMETRY"),
                false,
            ),
            (
                "local-geometry",
                "mss_ui_key",
                Some("STALE_GEOMETRY"),
                false,
            ),
            (
                "router-geometry",
                "mss_ui_mouse",
                Some("STALE_GEOMETRY"),
                false,
            ),
            (
                "router-geometry",
                "mss_ui_key",
                Some("STALE_GEOMETRY"),
                false,
            ),
            (
                "unverified-geometry",
                "mss_ui_mouse",
                Some("OUTCOME_UNKNOWN"),
                false,
            ),
            ("stale", "mss_ui_mouse", Some("STALE_FRAME"), false),
            ("stale-key", "mss_ui_key", Some("OUTCOME_UNKNOWN"), true),
            (
                "malformed-stale",
                "mss_ui_mouse",
                Some("OUTCOME_UNKNOWN"),
                true,
            ),
            ("omitted-flag", "mss_ui_key", None, false),
            ("string-flag", "mss_ui_key", Some("OUTCOME_UNKNOWN"), true),
            ("number-flag", "mss_ui_mouse", Some("OUTCOME_UNKNOWN"), true),
            ("null-flag", "mss_ui_key", Some("OUTCOME_UNKNOWN"), true),
            ("bad-live", "mss_ui_mouse", Some("WINDOW_UNVERIFIED"), false),
            ("bad-closed", "mss_ui_key", Some("WINDOW_UNVERIFIED"), false),
        ] {
            let guarded = matches!(case, "stale" | "malformed-stale" | "stale-key");
            let mut child = fixture(&format!("input-response:{tool}:{case}"));
            let stdio = connect(&mut child);
            let mut peer = Peer {
                child,
                stdio,
                stopping: Arc::new(AtomicBool::new(false)),
                deadline: Instant::now() + Duration::from_secs(2),
                failure: None,
                sequence: 0,
                retained_grab_metadata_only: false,
                frame_sequence_supported: guarded,
                recording_root: PathBuf::new(),
                recordings: HashMap::new(),
            };
            let session = owned_session_fixture();
            let event = if tool == "mss_ui_mouse" {
                Input::Click {
                    point: DVec2 { x: 10.0, y: 20.0 },
                    button: 0,
                    modifiers: KeyModifiers::default(),
                }
            } else {
                Input::Text("fixture".into())
            };
            let reply = peer.perform(
                0,
                Job::Input {
                    session,
                    geometry: InputGeometry {
                        resize: ResizeGeometry {
                            requested: [800, 600],
                            layout: [800.0, 600.0],
                            dpi: 1.0,
                        },
                        pixels: [800, 600],
                    },
                    frame_sequence: if guarded {
                        FrameSequence::Observed(4)
                    } else {
                        FrameSequence::Legacy
                    },
                    event,
                },
            );
            let connection_failure = peer.failure.clone();
            let fenced = connection_failure
                .as_ref()
                .map(|_| peer.tool("mss_status", "{}"));
            let stopped = peer.stdio.stop(Instant::now() + Duration::from_secs(1));
            let exited = confirm_router_exit(
                &mut peer.child,
                Instant::now() + Duration::from_secs(2),
                Some(&mut peer.stdio),
            );
            if exited.is_err() {
                kill_fixture(&mut peer.child);
            }
            assert!(stopped);
            assert!(exited.is_ok(), "{case}: {exited:?}");
            let Ok(Reply::Input { result, .. }) = reply else {
                panic!("{case}: no input result");
            };
            if let Some(expected) = expected_error {
                let error = result.expect_err(case);
                if expected == "STALE_GEOMETRY" {
                    assert_eq!(error, STALE_INPUT_GEOMETRY);
                }
                assert!(
                    error.starts_with(&format!("MSS · {expected}")),
                    "{case}: {error}"
                );
            } else {
                assert!(result.is_ok(), "{case}: {result:?}");
            }
            assert_eq!(connection_failure.is_some(), lost, "{case}");
            if let Some(fenced) = fenced {
                assert!(
                    matches!(fenced, Err(error) if error.contains("NOT_DISPATCHED")),
                    "{case}"
                );
            }
        }
    }

    #[test]
    fn compact_preview_enforces_regular_wire_reply_budget() {
        let frame = frame_tests::Fixture::new();
        let resize = ResizeGeometry {
            requested: [1, 1],
            layout: [1.0, 1.0],
            dpi: 1.0,
        };
        let mut metadata = frame.capture("budget.png", frame.0.pid);
        let digest = metadata.get("sha256").unwrap().as_str().unwrap().to_owned();
        let fields = metadata.as_object_mut().unwrap();
        fields.insert(
            "layout_size".into(),
            JsonValue::Array(vec![1_u64.into(); 2]),
        );
        fields.insert("dpi".into(), JsonValue::U64(1));
        fields.insert("frame_sequence".into(), JsonValue::U64(7));

        for size in [MAX_REPLY_BYTES, MAX_REPLY_BYTES + 1] {
            let mode = format!("bound-preview:wire:{size}:{}", metadata.serialize_json());
            let (reply, lost, sequence) = with_pipe_fixture(&mode, |peer| {
                peer.frame_sequence_supported = true;
                let reply = peer.preview(&frame.0, Some(&digest), Some((resize, [1, 1])));
                (reply, peer.failure.is_some(), peer.sequence)
            });
            assert_eq!(sequence, 1);
            if size == MAX_REPLY_BYTES {
                assert!(matches!(
                    reply,
                    Ok(Reply::PreviewUnchanged { sha256, sequence: FrameSequence::Observed(7) })
                        if sha256 == digest
                ));
                assert!(!lost);
            } else {
                let Err(error) = reply else {
                    panic!("preview accepted a {size}-byte metadata response");
                };
                let message = error.message();
                assert!(message.contains("TRANSPORT_LOST"), "{message}");
                assert!(message.contains("oversized response"), "{message}");
                assert!(lost);
            }
        }
    }

    #[test]
    fn frame_sequence_roundtrips_for_same_png_and_refuses_missing_value() {
        let frame = frame_tests::Fixture::new();
        let resize = ResizeGeometry {
            requested: [1, 1],
            layout: [1.0, 1.0],
            dpi: 1.0,
        };
        for (value, expected) in [
            (None, FrameSequence::Unverified),
            (Some(JsonValue::U64(0)), FrameSequence::Observed(0)),
            (Some(JsonValue::U64(9)), FrameSequence::Observed(9)),
            (Some(JsonValue::Bool(true)), FrameSequence::Unverified),
            (
                Some(JsonValue::U64(i64::MAX as u64 + 1)),
                FrameSequence::Unverified,
            ),
        ] {
            let mut result = frame.capture("preview.png", frame.0.pid);
            let digest = result.get("sha256").unwrap().as_str().unwrap().to_owned();
            let fields = result.as_object_mut().unwrap();
            fields.insert(
                "layout_size".into(),
                JsonValue::Array(vec![1_u64.into(); 2]),
            );
            fields.insert("dpi".into(), JsonValue::U64(1));
            if let Some(value) = value {
                fields.insert("frame_sequence".into(), value);
            }
            let mut child = fixture(&format!("bound-preview:{}", result.serialize_json()));
            let stdio = connect(&mut child);
            let mut peer = Peer {
                child,
                stdio,
                stopping: Arc::new(AtomicBool::new(false)),
                deadline: Instant::now() + Duration::from_secs(2),
                failure: None,
                sequence: 0,
                retained_grab_metadata_only: false,
                frame_sequence_supported: true,
                recording_root: PathBuf::new(),
                recordings: HashMap::new(),
            };
            let reply = peer.preview(&frame.0, Some(&digest), Some((resize, [1, 1])));
            let exited = peer.close();
            assert!(exited.is_ok(), "{exited:?}");
            let Ok(Reply::PreviewUnchanged { sha256, sequence }) = reply else {
                panic!("expected a verified unchanged PNG");
            };
            assert_eq!(sha256, digest);
            assert_eq!(sequence, expected);
        }
        assert_eq!(
            FrameSequence::from_reply(true, Some(&JsonValue::U64(0)), 1),
            FrameSequence::Unverified
        );
        assert_eq!(
            FrameSequence::from_reply(true, Some(&JsonValue::U64(5)), 1),
            FrameSequence::Observed(5)
        );
        assert!(FrameSequence::Unverified.argument(true).is_err());
        assert!(FrameSequence::Observed(5).argument(false).is_err());
        assert!(FrameSequence::Legacy.argument(true).is_err());
    }

    #[test]
    fn human_input_channel_unavailable_finishes_only_the_recording() {
        let recordings = recording::tests::Fixture::new();
        let recording = recordings.recording();
        let directory = recording.directory.clone();
        let mut child = fixture("input-response:mss_ui_mouse:unavailable");
        let stdio = connect(&mut child);
        let session = owned_session_fixture();
        let mut peer = Peer {
            child,
            stdio,
            stopping: Arc::new(AtomicBool::new(false)),
            deadline: Instant::now() + Duration::from_secs(2),
            failure: None,
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root: directory.parent().unwrap().to_path_buf(),
            recordings: HashMap::from([(0, (session.id.clone(), recording))]),
        };
        let reply = peer.perform(
            0,
            Job::Input {
                session,
                geometry: InputGeometry {
                    resize: ResizeGeometry {
                        requested: [800, 600],
                        layout: [800.0, 600.0],
                        dpi: 1.0,
                    },
                    pixels: [800, 600],
                },
                frame_sequence: FrameSequence::Legacy,
                event: Input::Move {
                    point: DVec2 { x: 10.0, y: 20.0 },
                    modifiers: KeyModifiers::default(),
                },
            },
        );
        let failed_connection = peer.failure.is_some();
        let exited = peer.close();
        assert!(exited.is_ok(), "{exited:?}");
        let Ok(Reply::Input { result, recording }) = reply else {
            panic!("missing input result");
        };
        assert!(matches!(result, Err(error) if error.starts_with("MSS · REMOTE_UNAVAILABLE")));
        assert!(!failed_connection, "only the guest channel was unavailable");
        let recording = recording.expect("the unavailable channel must stop its recording");
        assert!(!recording.active);
        let rows = recording::tests::log(&directory);
        assert_eq!(rows.len(), 3);
        assert_eq!(
            rows[1].get("event").and_then(JsonValue::as_str),
            Some("action")
        );
        assert_eq!(
            rows[2].get("event").and_then(JsonValue::as_str),
            Some("finish")
        );
        assert_eq!(
            rows[2].get("reason").and_then(JsonValue::as_str),
            Some("REMOTE_UNAVAILABLE")
        );
    }

    #[test]
    fn valid_reply_roundtrip_and_orderly_eof() {
        let mut child = fixture("normal");
        let mut stdio = connect(&mut child);
        let stopping = AtomicBool::new(false);
        let response = stdio.request(
            "first".into(),
            Some((1, 4096)),
            Instant::now() + Duration::from_secs(2),
            &stopping,
        );
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        let exited = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_secs(1),
            Some(&mut stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut child);
        }
        let payload = response.unwrap().unwrap();
        assert!(
            payload
                .get("result")
                .and_then(|result| result.get("confirmed"))
                .is_some()
        );
        assert!(stopped);
        assert!(exited.is_ok(), "{exited:?}");
    }

    fn wait_for_shutdown_marker(path: &Path) -> bool {
        let deadline = Instant::now() + Duration::from_secs(3);
        while !path.is_file() && Instant::now() < deadline {
            thread::sleep(POLL_INTERVAL);
        }
        path.is_file()
    }

    #[test]
    fn shutdown_observes_router_while_recording_finalization_is_waiting() {
        let recordings = recording::tests::Fixture::new();
        let recording = recordings.recording();
        let directory = recording.directory.clone();
        let mut child = fixture_command("recording-and-router-shutdown")
            .current_dir(&recordings.0)
            .spawn()
            .expect("start owned shutdown fixture");
        let stdio = connect(&mut child);
        let stopping = Arc::new(AtomicBool::new(false));
        let deadline = Instant::now() + Duration::from_secs(2);
        let sent = stdio.request("first".into(), None, deadline, &stopping);
        let observed_while_finishing = AtomicBool::new(false);
        let outcome = Peer {
            child,
            stdio,
            stopping,
            deadline,
            failure: None,
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root: recordings.0.clone(),
            recordings: HashMap::from([(0, ("fixture".into(), recording))]),
        }
        .close_with_recording_finalizer(|recording, reason| {
            fs::write(recordings.0.join("recording-started"), []).unwrap();
            let flushed = wait_for_shutdown_marker(&recordings.0.join("router-flushed"));
            observed_while_finishing.store(flushed, Ordering::Release);
            recording.finish(Evidence::default(), reason)
        });

        assert!(sent.is_ok(), "{sent:?}");
        assert!(outcome.is_ok(), "{outcome:?}");
        let rows = recording::tests::log(&directory);
        let terminal = rows.last().unwrap();
        assert_eq!(
            terminal.get("event").and_then(JsonValue::as_str),
            Some("finish")
        );
        assert_eq!(
            terminal.get("reason").and_then(JsonValue::as_str),
            Some("VIEWER_SHUTDOWN")
        );
        assert!(
            observed_while_finishing.load(Ordering::Acquire),
            "router output could not drain while recording finalization was held"
        );
    }

    fn assert_shutdown_recording_failure(
        mode: &str,
        expected_router_failure: bool,
        finalize_before_close: bool,
    ) {
        let recordings = recording::tests::Fixture::new();
        let failed = recordings.recording_with_read_only_log();
        let healthy = recordings.recording();
        let failed_dir = failed.directory.clone();
        let healthy_dir = healthy.directory.clone();
        let mut child = fixture(mode);
        let stdio = connect(&mut child);
        let stopping = Arc::new(AtomicBool::new(false));
        let deadline = Instant::now() + Duration::from_secs(2);
        let sent = stdio.request("first".into(), None, deadline, &stopping);
        let mut peer = Peer {
            child,
            stdio,
            stopping,
            deadline,
            failure: None,
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root: healthy_dir.parent().unwrap().to_path_buf(),
            recordings: HashMap::from([
                (0, ("fixture-a".into(), failed)),
                (1, ("fixture-b".into(), healthy)),
            ]),
        };
        let outcome = if finalize_before_close {
            let failed_stop = peer
                .finalize_recording(0, Evidence::default(), "STOPPED")
                .unwrap();
            let healthy_stop = peer
                .finalize_recording(1, Evidence::default(), "STOPPED")
                .unwrap();
            assert!(!failed_stop.active && failed_stop.message.contains("Recording error"));
            assert!(!healthy_stop.active && healthy_stop.message.starts_with("Stopped"));
            // The UI abandons the result. Shutdown must still retain the failure.
            peer.close_with_recording_finalizer(|_, _| panic!("must not repeat an earlier Stop"))
        } else {
            peer.close()
        };

        assert!(sent.is_ok(), "{sent:?}");
        let healthy_log = recording::tests::log(&healthy_dir);
        let failed_log = recording::tests::log(&failed_dir);
        assert_eq!(
            healthy_log
                .last()
                .unwrap()
                .get("event")
                .and_then(JsonValue::as_str),
            Some("finish")
        );
        assert_eq!(
            failed_log
                .last()
                .unwrap()
                .get("event")
                .and_then(JsonValue::as_str),
            Some("start")
        );
        let error = outcome.expect_err("failed recording must be visible at shutdown");
        assert!(error.contains("RECORDING_FINALIZATION_FAILED"), "{error}");
        assert!(error.contains("failed to finish 1 recording(s)"), "{error}");
        assert_eq!(
            error.contains("CLEANUP_PENDING"),
            expected_router_failure,
            "{error}"
        );
        assert_eq!(
            error.contains("router exited:"),
            expected_router_failure,
            "{error}"
        );
    }

    #[test]
    fn shutdown_reports_recording_finalization_after_clean_router_exit() {
        assert_shutdown_recording_failure("normal", false, false);
    }

    #[test]
    fn shutdown_reports_recording_finalization_and_router_failure() {
        assert_shutdown_recording_failure("nonzero", true, false);
    }

    #[test]
    fn shutdown_reports_unconsumed_recording_stop_failure() {
        assert_shutdown_recording_failure("normal", false, true);
    }

    #[test]
    fn blocked_write_obeys_budget_and_shutdown_cancels_pipe_thread() {
        let mut child = fixture("not-reading");
        let mut stdio = connect(&mut child);
        let stopping = AtomicBool::new(false);
        let started = Instant::now();
        let error = stdio
            .request(
                "a".repeat(256 * 1024 - 1),
                None,
                started + Duration::from_millis(200),
                &stopping,
            )
            .unwrap_err();
        let elapsed = started.elapsed();
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        kill_fixture(&mut child);
        assert!(elapsed < Duration::from_secs(2));
        assert!(stopped);
        assert!(error.classify(true).0.contains("OUTCOME_UNKNOWN"));
        assert!(
            stdio
                .request(
                    "second".into(),
                    None,
                    Instant::now() + Duration::from_secs(1),
                    &stopping
                )
                .is_err()
        );
    }

    #[test]
    fn silent_peer_gets_eof_after_unknown_reply_without_replay() {
        let mut child = fixture("late");
        let mut stdio = connect(&mut child);
        let stopping = AtomicBool::new(false);
        let started = Instant::now();
        let error = stdio
            .request(
                "first".into(),
                Some((1, 4096)),
                started + Duration::from_millis(400),
                &stopping,
            )
            .unwrap_err();
        let elapsed = started.elapsed();
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        let exited = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_secs(1),
            Some(&mut stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut child);
        }
        assert!(elapsed < Duration::from_secs(2));
        assert!(stopped);
        assert!(exited.is_ok(), "{exited:?}");
        assert!(error.classify(true).0.contains("OUTCOME_UNKNOWN"));
    }

    fn delayed_read_fixture(mode: &str) -> (Child, Stdio, Receiver<()>, SyncSender<()>) {
        struct HeldRead {
            entered: SyncSender<()>,
            release: Receiver<()>,
        }

        impl Read for HeldRead {
            fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
                self.entered.send(()).unwrap();
                self.release.recv_timeout(Duration::from_secs(5)).unwrap();
                Ok(0)
            }
        }

        let mut child = fixture(mode);
        let input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let mut cancellation = PipeCancellation::for_child(&input, &output).unwrap();
        let (entered, reading) = mpsc::sync_channel(1);
        let (release, gate) = mpsc::sync_channel(1);
        let stdio = Stdio::open(
            input,
            HeldRead {
                entered,
                release: gate,
            },
            &mut cancellation,
        )
        .unwrap();
        drop(output);
        (child, stdio, reading, release)
    }

    #[test]
    fn delayed_exchange_release_allows_router_eof_before_original_deadline() {
        let (mut child, mut stdio, reading, release) = delayed_read_fixture("large-after-eof");
        let stopping = AtomicBool::new(false);
        let started = Instant::now();
        let request = stdio.request(
            "first".into(),
            Some((1, 4096)),
            started + Duration::from_millis(350),
            &stopping,
        );
        let entered = reading.recv_timeout(Duration::from_secs(1)).is_ok();
        let first_stop = stdio.stop(Instant::now());
        release.send(()).unwrap();
        let exited = confirm_router_exit(
            &mut child,
            started + Duration::from_secs(3),
            Some(&mut stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut child);
        }
        assert!(entered);
        assert!(matches!(request, Err(PipeFailure::AfterDispatch(_))));
        assert!(
            !first_stop,
            "the first stop budget expired before the worker could join"
        );
        assert!(exited.is_ok(), "{exited:?}");
        assert!(
            stdio.thread.is_none(),
            "the exchange worker was observed and joined"
        );
        assert_eq!(
            child.try_wait().unwrap().and_then(|status| status.code()),
            Some(0)
        );
    }

    #[test]
    fn early_router_exit_does_not_confirm_a_stalled_exchange_worker() {
        let (mut child, mut stdio, reading, release) = delayed_read_fixture("early-exit");
        let stopping = AtomicBool::new(false);
        let request = stdio.request(
            "first".into(),
            Some((1, 4096)),
            Instant::now() + Duration::from_millis(350),
            &stopping,
        );
        let entered = reading.recv_timeout(Duration::from_secs(1)).is_ok();
        let first_stop = stdio.stop(Instant::now());
        let router_exit =
            confirm_router_exit(&mut child, Instant::now() + Duration::from_secs(1), None);
        let error = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_millis(100),
            Some(&mut stdio),
        );
        release.send(()).unwrap();
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        if child.try_wait().unwrap().is_none() {
            kill_fixture(&mut child);
        }

        assert!(entered);
        assert!(matches!(request, Err(PipeFailure::AfterDispatch(_))));
        assert!(!first_stop);
        assert!(router_exit.is_ok(), "{router_exit:?}");
        assert!(stopped);
        assert!(
            matches!(error, Err(error) if error.contains("Desktop pipe exit was not confirmed"))
        );
    }

    #[test]
    fn router_exit_monitor_joins_worker_after_nonzero_exit() {
        let (mut child, mut stdio, reading, release) = delayed_read_fixture("nonzero");
        let request = stdio.request(
            "first".into(),
            Some((1, 4096)),
            Instant::now() + Duration::from_millis(350),
            &AtomicBool::new(false),
        );
        let entered = reading.recv_timeout(Duration::from_secs(1)).is_ok();
        let nonzero =
            confirm_router_exit(&mut child, Instant::now() + Duration::from_secs(2), None);
        let code = child.try_wait().unwrap().and_then(|status| status.code());
        let initial_stop = stdio.stop(Instant::now());
        let pending = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_millis(100),
            Some(&mut stdio),
        );
        let released = release.send(()).is_ok();
        let observed = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_secs(2),
            Some(&mut stdio),
        );
        let joined = stdio.thread.is_none();
        if !joined {
            stdio.stop(Instant::now() + Duration::from_secs(1));
        }
        if code.is_none() {
            kill_fixture(&mut child);
        }

        assert!(matches!(request, Err(PipeFailure::AfterDispatch(_))));
        assert!(entered && released);
        assert!(nonzero.is_err());
        assert_eq!(code, Some(5));
        assert!(!initial_stop);
        let pending = pending.unwrap_err();
        assert!(pending.contains("router exited:"));
        assert!(pending.contains("Desktop pipe exit was not confirmed"));
        let error = observed.unwrap_err();
        assert!(error.contains("CLEANUP_PENDING") && error.contains("router exited:"));
        assert!(
            joined,
            "the exchange worker must be joined after router exit"
        );
    }

    #[test]
    fn router_exit_monitor_drains_owned_pipe_after_worker_failure() {
        let (mut child, mut stdio, reading, release) = delayed_read_fixture("large-after-eof");
        let request = stdio.request(
            "first".into(),
            Some((1, 4096)),
            Instant::now() + Duration::from_millis(350),
            &AtomicBool::new(false),
        );
        let entered = reading.recv_timeout(Duration::from_secs(1)).is_ok();
        let initial_stop = stdio.stop(Instant::now());
        // The held test reader panics on a disconnected gate. Its original stdin drops,
        // and the router may need its stdout drained before it can complete.
        drop(release);
        let observed = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_secs(2),
            Some(&mut stdio),
        );
        let code = child.try_wait().unwrap().and_then(|status| status.code());
        let output_taken = stdio.cancellation.stdout.is_none();
        if code.is_none() {
            kill_fixture(&mut child);
        }

        assert!(matches!(request, Err(PipeFailure::AfterDispatch(_))));
        assert!(entered);
        assert!(!initial_stop);
        let error = observed.unwrap_err();
        assert!(error.contains("CLEANUP_PENDING") && error.contains("Desktop pipe worker failed"));
        assert!(stdio.thread.is_none());
        assert!(
            output_taken,
            "the retained stdout must be handed to the monitor"
        );
        assert_eq!(code, Some(0));
    }

    #[cfg(windows)]
    fn check_broken_stderr_cleanup() {
        let diagnostic = io::stderr()
            .lock()
            .write_all(b"stderr fixture probe\n")
            .expect_err("the fixture's stderr pipe must be broken");
        {
            let mut out = io::stdout().lock();
            writeln!(
                out,
                "MSS_BROKEN_STDERR={:?};win32={:?}",
                diagnostic.kind(),
                diagnostic.raw_os_error()
            )
            .unwrap();
            out.flush().unwrap();
        }

        check_failed_router_cleanup();
    }

    fn check_failed_router_cleanup() {
        let mut child = fixture("nonzero-after-eof");
        let stdio = connect(&mut child);
        let stopping = Arc::new(AtomicBool::new(false));
        stdio
            .request(
                "owned exit fixture".into(),
                None,
                Instant::now() + Duration::from_secs(2),
                &stopping,
            )
            .unwrap();
        let peer = Peer {
            child,
            stdio,
            stopping,
            deadline: Instant::now() + Duration::from_secs(2),
            failure: Some("MSS · fixture transport error".into()),
            sequence: 0,
            retained_grab_metadata_only: false,
            frame_sequence_supported: false,
            recording_root: PathBuf::new(),
            recordings: HashMap::new(),
        };
        let cleanup = peer
            .close_after_failure("MSS · fixture transport error")
            .unwrap_err();
        assert!(
            cleanup.contains("CLEANUP_PENDING") && cleanup.contains("router exited: exit code: 5"),
            "{cleanup}"
        );
        assert!(!cleanup.contains("exit was not confirmed"), "{cleanup}");
        println!("MSS_RETAINED_CLEANUP={cleanup}");
    }

    fn check_locked_stderr_cleanup() {
        let (locked, lock_ready) = mpsc::channel();
        let (_release, hold) = mpsc::channel::<()>();
        thread::spawn(move || {
            let _lock = io::stderr().lock();
            locked.send(()).unwrap();
            let _ = hold.recv();
        });
        lock_ready.recv_timeout(Duration::from_secs(2)).unwrap();
        println!("MSS_STDERR_LOCK_HELD");
        io::stdout().flush().unwrap();

        check_failed_router_cleanup();
        let make_worker = |thread| {
            let (_, completions) = mpsc::channel();
            Worker {
                jobs: None,
                completions,
                stopping: Arc::new(AtomicBool::new(true)),
                thread,
            }
        };
        let failed = make_worker(thread::spawn(
            || Err("MSS · fixture cleanup failure".into()),
        ));
        let deadline = Instant::now() + Duration::from_secs(2);
        while !failed.is_finished() && Instant::now() < deadline {
            thread::sleep(POLL_INTERVAL);
        }
        assert!(failed.is_finished());
        crate::tests::poll_close_fixture(failed, deadline);
        println!("MSS_FAILED_CLOSE_RETURNED");

        let (release_worker, worker_gate) = mpsc::channel::<()>();
        let stalled = make_worker(thread::spawn(move || {
            let _ = worker_gate.recv();
            Ok(())
        }));
        crate::tests::poll_close_fixture(stalled, Instant::now());
        let _ = release_worker.send(());
        println!("MSS_EXPIRED_CLOSE_RETURNED");

        for _ in 0..32 {
            report_shutdown_error(format_args!("MSS · fixture diagnostic backlog"));
        }
        println!("MSS_DIAGNOSTIC_SUBMISSIONS_RETURNED");
        io::stdout().flush().unwrap();
        // Leave the diagnostic lock held through exit.
        std::process::exit(0);
    }

    fn run_shutdown_diagnostic_fixture(mode: &str, break_pipe: bool) -> (ExitStatus, String) {
        let mut child = fixture_command(mode)
            .stderr(StdioConfig::piped())
            .spawn()
            .expect("start the owned diagnostic fixture");
        if break_pipe {
            drop(child.stderr.take().unwrap());
        }
        writeln!(child.stdin.take().unwrap(), "run").unwrap();
        collect_shutdown_fixture_result(&mut child, mode)
    }

    fn collect_shutdown_fixture_result(child: &mut Child, mode: &str) -> (ExitStatus, String) {
        let deadline = Instant::now() + Duration::from_secs(8);
        let (status, timed_out) = loop {
            if let Some(status) = child.try_wait().unwrap() {
                break (status, false);
            }
            if Instant::now() >= deadline {
                break (kill_fixture(child), true);
            }
            thread::sleep(POLL_INTERVAL);
        };
        let mut output = String::new();
        child
            .stdout
            .take()
            .unwrap()
            .take(8192)
            .read_to_string(&mut output)
            .unwrap();
        assert!(!timed_out, "{mode} missed its deadline: {output}");
        (status, output)
    }

    #[test]
    fn locked_stderr_does_not_delay_router_cleanup_or_desktop_exit() {
        let (status, output) = run_shutdown_diagnostic_fixture("locked-stderr-cleanup", false);
        assert!(status.success(), "{status}: {output}");
        for marker in [
            "MSS_STDERR_LOCK_HELD",
            "MSS_RETAINED_CLEANUP=",
            "router exited: exit code: 5",
            "MSS_FAILED_CLOSE_RETURNED",
            "MSS_EXPIRED_CLOSE_RETURNED",
            "MSS_DIAGNOSTIC_SUBMISSIONS_RETURNED",
        ] {
            assert!(output.contains(marker), "{marker}: {output}");
        }
        println!("{output}");
    }

    #[test]
    fn writable_stderr_receives_diagnostics_for_confirmed_router_exit() {
        let mode = "live-stderr-cleanup";
        let mut child = fixture_command(mode)
            .stderr(StdioConfig::piped())
            .spawn()
            .expect("start the owned diagnostic fixture");
        let stderr = child.stderr.take().unwrap();
        let (ready, diagnostics) = mpsc::channel();
        let reader = thread::spawn(move || {
            let mut stderr = BufReader::new(stderr);
            let mut lines = String::new();
            for _ in 0..2 {
                if stderr.read_line(&mut lines).unwrap() == 0 {
                    break;
                }
            }
            let _ = ready.send(lines);
        });

        let mut input = child.stdin.take().unwrap();
        writeln!(input, "run").unwrap();
        let delivered = diagnostics.recv_timeout(Duration::from_secs(5));
        drop(input);
        let (status, output) = collect_shutdown_fixture_result(&mut child, mode);
        reader.join().unwrap();

        let delivered = delivered.expect("the open diagnostic pipe did not receive two messages");
        assert!(status.success(), "{status}: {output}");
        assert!(output.contains("MSS_RETAINED_CLEANUP="), "{output}");
        assert!(
            delivered.contains("MSS · fixture transport error"),
            "{delivered}"
        );
        assert!(
            delivered.contains("CLEANUP_PENDING")
                && delivered.contains("router exited: exit code: 5"),
            "{delivered}"
        );
    }

    #[test]
    fn broken_stderr_does_not_interrupt_owned_router_cleanup() {
        let (status, output) = run_shutdown_diagnostic_fixture("broken-stderr-cleanup", true);
        assert!(output.contains("MSS_BROKEN_STDERR="), "{status}: {output}");
        assert!(status.success(), "{status}: {output}");
        assert!(
            output.contains("MSS_RETAINED_CLEANUP=")
                && output.contains("router exited: exit code: 5"),
            "{output}"
        );
        println!("{output}");
    }

    #[test]
    fn router_exit_drains_full_stdout_after_stdin_eof() {
        let mut child = fixture("large-after-eof");
        let mut stdio = connect(&mut child);
        let stopping = AtomicBool::new(false);
        let requested = stdio.request(
            "first".into(),
            None,
            Instant::now() + Duration::from_secs(1),
            &stopping,
        );
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        let started = Instant::now();
        let exited = confirm_router_exit(
            &mut child,
            started + Duration::from_secs(2),
            Some(&mut stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut child);
        }
        assert!(requested.is_ok());
        assert!(stopped);
        assert!(exited.is_ok(), "{exited:?}");
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn urgent_stop_before_budget_releases_pipe_and_admits_no_new_request() {
        let mut child = fixture("silent");
        let mut stdio = connect(&mut child);
        let stopping = AtomicBool::new(false);
        let started = Instant::now();
        let error = thread::scope(|scope| {
            scope.spawn(|| {
                thread::sleep(Duration::from_millis(200));
                stopping.store(true, Ordering::Release);
            });
            stdio.request(
                "first".into(),
                Some((1, 4096)),
                started + Duration::from_secs(8),
                &stopping,
            )
        })
        .unwrap_err();
        let elapsed = started.elapsed();
        let refused = stdio
            .request(
                "second".into(),
                None,
                Instant::now() + Duration::from_secs(1),
                &stopping,
            )
            .unwrap_err();
        let stopped = stdio.stop(Instant::now() + Duration::from_secs(1));
        let exited = confirm_router_exit(
            &mut child,
            Instant::now() + Duration::from_secs(1),
            Some(&mut stdio),
        );
        if exited.is_err() {
            kill_fixture(&mut child);
        }
        assert!(elapsed < Duration::from_secs(2));
        assert!(error.classify(true).0.contains("OUTCOME_UNKNOWN"));
        assert!(matches!(refused, PipeFailure::BeforeDispatch(_)));
        assert!(stopped);
        assert!(exited.is_ok(), "{exited:?}");
    }

    #[test]
    fn bad_response_id_terminates_pipe_and_before_dispatch_is_distinct() {
        let stopping = AtomicBool::new(false);
        let mut stdio = Stdio::open(
            Vec::new(),
            Cursor::new(
                br#"{"jsonrpc":"2.0","id":5,"result":{}}"#
                    .iter()
                    .copied()
                    .chain(*b"\n")
                    .collect::<Vec<_>>(),
            ),
            &mut PipeCancellation::default(),
        )
        .unwrap();
        let error = stdio
            .request(
                "first".into(),
                Some((1, 4096)),
                Instant::now() + Duration::from_secs(1),
                &stopping,
            )
            .unwrap_err();
        let (code, poisoned) = error.classify(true);
        assert!(poisoned && code.contains("OUTCOME_UNKNOWN"));
        let expired = stdio
            .request("second".into(), None, Instant::now(), &stopping)
            .unwrap_err();
        assert!(matches!(expired, PipeFailure::BeforeDispatch(_)));
        assert!(stdio.stop(Instant::now() + Duration::from_secs(1)));
    }

    #[test]
    fn startup_pipe_failure_drains_router_output_after_eof_and_observes_exit() {
        let (error, exited) = startup_pipe_failure_fixture("output", Duration::from_secs(3));
        assert_eq!(
            error,
            "MSS MCP pipe setup: synthetic worker creation failure"
        );
        assert_eq!(exited, Some(true));
    }

    #[test]
    fn startup_pipe_failure_preserves_cleanup_pending_for_owned_router() {
        let (error, exited) = startup_pipe_failure_fixture("hold", Duration::from_millis(250));
        assert!(
            error.contains("synthetic worker creation failure"),
            "{error}"
        );
        assert!(error.contains("CLEANUP_PENDING"), "{error}");
        assert_eq!(exited, None);
    }

    fn startup_pipe_failure_fixture(mode: &str, budget: Duration) -> (String, Option<bool>) {
        let mut child = fixture(&format!("startup-eof:{mode}"));
        let ready = BufReader::new(child.stdout.as_mut().unwrap())
            .lines()
            .any(|line| line.unwrap() == "MSS_FIXTURE_READY");
        let result = open_router_stdio(&mut child, budget, |_, _, _| {
            Err(io::Error::other("synthetic worker creation failure"))
        });
        let exited = child.try_wait().unwrap().map(|status| status.success());
        if exited.is_none() {
            kill_fixture(&mut child);
        }
        assert!(ready);
        let error = result.err().expect("fixture must refuse startup");
        (error, exited)
    }

    #[test]
    fn router_cleanup_reports_unconfirmed_exit_and_leaves_process_running() {
        let mut child = fixture("hang-on-eof");
        let mut stdin = child.stdin.take().unwrap();
        writeln!(stdin, "fixture").unwrap();
        drop(stdin);
        let started = Instant::now();
        let error = confirm_router_exit(&mut child, started + Duration::from_millis(250), None)
            .unwrap_err();
        let alive = child.try_wait().unwrap().is_none();
        kill_fixture(&mut child);
        assert!(started.elapsed() < Duration::from_secs(2));
        assert!(alive);
        assert!(error.contains("CLEANUP_PENDING"));
    }
}

#[cfg(test)]
mod window_tests {
    use super::*;

    fn recorded_tree(window: &str, value: &str) -> JsonValue {
        object([(
            "trees",
            JsonValue::Array(vec![object([
                ("window", window.into()),
                ("focus", "1e".into()),
                (
                    "nodes",
                    JsonValue::Array(vec![object([("id", "1e".into()), ("value", value.into())])]),
                ),
            ])]),
        )])
    }

    #[test]
    fn recorded_observation_refuses_reused_semantic_window_slot() {
        let event = Input::Text("fixture".into());
        let before = recorded_tree("1:7", "original");
        let same_window = recorded_tree("1:7", "changed");
        let same_slot = recorded_tree("2:7", "changed");
        let observed = observation(&event, Some(&before), Some(&same_window)).unwrap();
        assert_eq!(observed.get("observed_change"), Some(&true.into()));
        let unchanged = observation(&event, Some(&before), Some(&before)).unwrap();
        assert_eq!(unchanged.get("observed_change"), Some(&false.into()));
        assert!(observation(&event, Some(&before), Some(&same_slot)).is_none());
        let without_prior = observation(&event, None, Some(&same_window)).unwrap();
        assert_eq!(without_prior.get("observed_change"), Some(&false.into()));
        assert_eq!(without_prior.get("before"), Some(&JsonValue::Null));
    }

    #[test]
    fn recorded_tree_requires_one_canonical_key_for_the_selected_slot() {
        let selected = recorded_tree("0:7", "selected");
        let other = recorded_tree("2:6", "other");
        let same_slot = recorded_tree("2:7", "duplicate slot");
        let event = Input::Text("fixture".into());
        let response = object([(
            "trees",
            JsonValue::Array(vec![
                tree_window(&other).unwrap().clone(),
                tree_window(&selected).unwrap().clone(),
            ]),
        )]);
        assert_eq!(
            select_semantic_window(&response, 7).ok(),
            tree_window(&selected)
        );
        assert!(select_semantic_window(&response, 8).is_err());
        assert!(observation(&event, Some(&response), Some(&selected)).is_none());
        assert!(observation(&event, Some(&selected), Some(&response)).is_none());
        let ambiguous = object([(
            "trees",
            JsonValue::Array(vec![
                tree_window(&selected).unwrap().clone(),
                tree_window(&same_slot).unwrap().clone(),
            ]),
        )]);
        assert!(select_semantic_window(&ambiguous, 7).is_err());
        for key in ["7", "bad:7", "1:2:7", "1:07", "+1:7", "4294967296:7"] {
            let malformed = recorded_tree(key, "invalid");
            assert!(select_semantic_window(&malformed, 7).is_err(), "{key}");
            assert!(
                observation(&event, Some(&selected), Some(&malformed)).is_none(),
                "{key}"
            );
        }
    }

    #[test]
    fn human_view_capabilities_require_explicit_flags_and_current_connection_role() {
        let mut app = object([
            ("mode", "read".into()),
            ("human_view_resize", true.into()),
            ("human_view_control", "true".into()),
        ]);
        assert!(human_view_allowed(&app, true, "human_view_resize"));
        assert!(!human_view_allowed(&app, true, "human_view_control"));
        assert!(!human_view_allowed(&app, false, "human_view_resize"));
        assert!(!human_view_allowed(&object([]), true, "human_view_resize"));
        app.as_object_mut()
            .unwrap()
            .insert("mode".into(), "control".into());
        assert!(human_view_allowed(&app, false, "human_view_resize"));
    }

    fn status(windows: &[u64], closed: Option<u64>) -> JsonValue {
        let mut result = object([(
            "w",
            JsonValue::Array(
                windows
                    .iter()
                    .map(|id| object([("i", (*id).into())]))
                    .collect(),
            ),
        )]);
        if let Some(id) = closed {
            result.as_object_mut().unwrap().insert(
                "closed".into(),
                JsonValue::Array(vec![object([("i", id.into()), ("by", "user".into())])]),
            );
        }
        result
    }

    #[test]
    fn implicit_window_requires_one_unambiguous_live_slot() {
        assert_eq!(implicit_window(&status(&[0], None)).unwrap(), 0);
        assert!(implicit_window(&status(&[], None)).is_err());
        assert!(implicit_window(&status(&[0, 1], None)).is_err());
        assert!(implicit_window(&status(&[1, 1], None)).is_err());
    }

    #[test]
    fn implicit_window_rejects_observed_recycling_after_user_close() {
        assert!(implicit_window(&status(&[7], Some(7))).is_err());
        assert_eq!(implicit_window(&status(&[7], Some(8))).unwrap(), 7);
    }

    #[test]
    fn bound_window_never_falls_back_and_refuses_ambiguous_or_closed_slot() {
        assert!(bound_window(&status(&[8, 7], Some(8)), 7).is_ok());
        assert!(bound_window(&status(&[8], None), 7).is_err());
        assert!(bound_window(&status(&[7, 7], None), 7).is_err());
        assert!(bound_window(&status(&[7, 8], Some(7)), 7).is_err());
        assert!(bound_window(&status(&[7, 8], None), 7).is_ok());
    }

    #[test]
    fn bound_window_rejects_invalid_neighbor_or_close_history() {
        for invalid in [
            r#"{"w":[{"i":7},{"i":8},{"i":8}]}"#,
            r#"{"w":[{"i":7},{"i":true}]}"#,
            r#"{"w":[{"i":7},{}]}"#,
            r#"{"w":[{"i":7}],"closed":[{"i":7.0}]}"#,
            r#"{"w":[{"i":7}],"closed":[{"i":8},{"i":8}]}"#,
            r#"{"w":[{"i":7}],"closed":[{"i":-1}]}"#,
            r#"{"w":[{"i":7}],"closed":[null]}"#,
        ] {
            let status = JsonValue::deserialize_json_strict(invalid).unwrap();
            assert!(bound_window(&status, 7).is_err(), "{invalid}");
        }
    }
}

#[cfg(test)]
mod frame_tests {
    use super::*;

    #[test]
    fn reply_field_moves_the_owned_payload_without_cloning() {
        for field in ["result", "structuredContent"] {
            let mut reply = object([
                (field, object([("data", "fixture-base64".into())])),
                ("isError", true.into()),
            ]);
            let address = reply
                .get(field)
                .unwrap()
                .get("data")
                .unwrap()
                .as_str()
                .unwrap()
                .as_ptr();

            let extracted = take_reply_field(&mut reply, field).unwrap();
            let data = extracted.get("data").unwrap().as_str().unwrap();
            assert_eq!(data, "fixture-base64");
            assert_eq!(data.as_ptr(), address, "reply payload was cloned");
            assert!(reply.get(field).is_none());
            assert_eq!(reply.get("isError"), Some(&JsonValue::Bool(true)));
            assert!(take_reply_field(&mut reply, field).is_none());
        }
    }

    pub(super) const PNG: &[u8] = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0dIDAT\x78\x9c\x63\x30\x36\x36\xfe\x0f\x00\x02\xcf\x01\x99\x11\xbc\x4f\x2b\x00\x00\x00\x00IEND\xae\x42\x60\x82";
    const REPLACEMENT: &[u8] = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0dIDAT\x78\x9c\x63\x28\x2c\x2c\xfc\x0f\x00\x04\xfd\x02\x53\x34\xd7\x6c\x5d\x00\x00\x00\x00IEND\xae\x42\x60\x82";
    const DIGEST: &str = "fcd989f3c5b4859900a8bb8be7c6ede095605ca873c24ce3e33cb0a60a7fec51";

    pub(super) struct Fixture(pub(super) Session);

    impl Fixture {
        pub(super) fn new() -> Self {
            static NEXT: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
            let directory = std::env::temp_dir().join(format!(
                "mss-desktop-frame-{}-{}-{}",
                std::process::id(),
                SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap()
                    .as_nanos(),
                NEXT.fetch_add(1, Ordering::Relaxed),
            ));
            fs::create_dir(&directory).unwrap();
            Self(Session {
                artifacts: fs::canonicalize(directory).unwrap(),
                ..owned_session_fixture()
            })
        }

        pub(super) fn undecodable_resize(&self) -> JsonValue {
            let mut response = self.capture("resize.png", self.0.pid);
            let path = self.0.artifacts.join("resize.png");
            let mut png = PNG.to_vec();
            // Preserve the IDAT bounds and CRC but damage the zlib stream.
            png[41] = 0;
            let crc = !update_png_crc(u32::MAX, &png[37..54]);
            png[54..58].copy_from_slice(&crc.to_be_bytes());
            assert!(validate_frame_chunks(png.as_slice(), [1, 1], None).is_ok());
            assert!(ImageBuffer::from_png(&png).is_err());
            fs::write(&path, &png).unwrap();

            response
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), frame_digest(sha256_hash(&png)).into());
            fs::write(path.with_extension("json"), response.serialize_json()).unwrap();
            add_resize_status(&mut response, &self.0, [1.0, 1.0], 1.0);
            response
        }

        pub(super) fn capture(&self, file: &str, pid: u64) -> JsonValue {
            let path = self.0.artifacts.join(file);
            fs::write(&path, PNG).unwrap();
            let result = object([
                ("app_id", self.0.id.clone().into()),
                ("pid", self.0.pid.into()),
                ("app_birth_utc", self.0.birth.as_deref().unwrap().into()),
                ("w", self.0.window.into()),
                ("png", path.to_str().unwrap().into()),
                ("sz", JsonValue::Array(vec![1_u64.into(), 1_u64.into()])),
                ("sha256", DIGEST.into()),
                ("capture_kind", "pixels".into()),
            ]);
            let mut receipt = result.clone();
            receipt
                .as_object_mut()
                .unwrap()
                .insert("pid".into(), pid.into());
            fs::write(path.with_extension("json"), receipt.serialize_json()).unwrap();
            result
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.0.artifacts).unwrap();
        }
    }

    #[test]
    fn preview_rejects_replaced_bytes_even_when_the_reported_hash_is_unchanged() {
        let fixture = Fixture::new();
        let result = fixture.capture("preview.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("preview.png");
        assert_eq!(PNG.len(), REPLACEMENT.len());
        assert!(ImageBuffer::from_png(REPLACEMENT).is_ok());
        fs::write(path, REPLACEMENT).unwrap();
        assert!(Peer::load_frame(&fixture.0, &result, None, None).is_err());
        assert!(Peer::load_frame(&fixture.0, &result, None, Some(DIGEST)).is_err());
    }

    #[test]
    fn resize_limit_checks_reported_area_before_opening_the_png() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("oversized.png", fixture.0.pid);
        result.as_object_mut().unwrap().insert(
            "sz".into(),
            JsonValue::Array(vec![4097_u64.into(), 4096_u64.into()]),
        );
        let resize = ResizeGeometry {
            requested: [4097, 4096],
            layout: [4097.0, 4096.0],
            dpi: 1.0,
        };
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, Some(resize), None),
            Err(error) if error.contains("pixel limit")
        ));
    }

    #[test]
    fn static_frame_budget_accepts_exact_limits_and_rejects_overflow() {
        let report = |width: u64, height: u64| {
            object([("sz", JsonValue::Array(vec![width.into(), height.into()]))])
        };
        assert_eq!(frame_pixels(&report(4096, 4096)).unwrap(), [4096, 4096]);
        assert_eq!(frame_pixels(&report(16_384, 1024)).unwrap(), [16_384, 1024]);
        assert!(frame_pixels(&report(1, 16_385)).is_err());
        assert!(frame_pixels(&report(4097, 4096)).is_err());
        assert!(frame_pixels(&report(0, 1)).is_err());
        assert!(frame_pixels(&report(u64::MAX, u64::MAX)).is_err());
    }

    // Two asymmetrically colored RGBA pixels and CRC-correct TIFF Orientation chunks.
    const TWO_PIXEL_PNG: &[u8] = b"\x89\x50\x4e\x47\x0d\x0a\x1a\x0a\x00\x00\x00\x0d\x49\x48\x44\x52\x00\x00\x00\x02\x00\x00\x00\x01\x08\x06\x00\x00\x00\xf4\x22\x7f\x8a\x00\x00\x00\x14\x49\x44\x41\x54\x78\x01\x01\x09\x00\xf6\xff\x00\xff\x00\x00\xff\x00\xff\x00\xff\x10\xf8\x03\xfd\xd9\x64\xbc\x53\x00\x00\x00\x00\x49\x45\x4e\x44\xae\x42\x60\x82";
    const EXIF_MIRROR: &[u8] = b"\x00\x00\x00\x1a\x65\x58\x49\x66\x49\x49\x2a\x00\x08\x00\x00\x00\x01\x00\x12\x01\x03\x00\x01\x00\x00\x00\x02\x00\x00\x00\x00\x00\x00\x00\x33\x02\x1f\xd3";
    const EXIF_ROTATE: &[u8] = b"\x00\x00\x00\x1a\x65\x58\x49\x66\x49\x49\x2a\x00\x08\x00\x00\x00\x01\x00\x12\x01\x03\x00\x01\x00\x00\x00\x06\x00\x00\x00\x00\x00\x00\x00\xb7\x48\x11\x29";

    fn png_with_chunk(chunk: &[u8]) -> Vec<u8> {
        let mut png = TWO_PIXEL_PNG.to_vec();
        png.splice(33..33, chunk.iter().copied());
        png
    }

    fn png_chunk(kind: &[u8; 4], payload: &[u8]) -> Vec<u8> {
        let mut chunk = u32::try_from(payload.len()).unwrap().to_be_bytes().to_vec();
        chunk.extend_from_slice(kind);
        chunk.extend_from_slice(payload);
        let crc = !update_png_crc(update_png_crc(u32::MAX, kind), payload);
        chunk.extend_from_slice(&crc.to_be_bytes());
        chunk
    }

    #[test]
    fn guest_png_refuses_ambiguous_16_bit_transparency() {
        let assemble = |depth, color, data: &[u8], transparent: Option<&[u8]>| {
            let mut header = TWO_PIXEL_PNG[16..29].to_vec();
            header[8] = depth;
            header[9] = color;
            let mut png = TWO_PIXEL_PNG[..8].to_vec();
            png.extend(png_chunk(b"IHDR", &header));
            if let Some(sample) = transparent {
                png.extend(png_chunk(b"tRNS", sample));
            }
            png.extend(png_chunk(b"IDAT", data));
            png.extend(png_chunk(b"IEND", b""));
            png
        };
        // Uncompressed filter-0 rows, including the zlib headers and Adler-32 values.
        let gray = b"\x78\x01\x01\x05\x00\xfa\xff\x00\x12\x34\x34\x12\x01\x63\x00\x8d";
        let rgb = b"\x78\x01\x01\x0d\x00\xf2\xff\x00\x12\x12\x23\x45\x56\x56\x12\x12\x45\x23\x56\x56\x0d\xc5\x02\x71";
        let symmetric = b"\x78\x01\x01\x05\x00\xfa\xff\x00\x12\x12\x12\x34\x00\xdb\x00\x6b";
        let symmetric_rgb = b"\x78\x01\x01\x0d\x00\xf2\xff\x00\x12\x12\x34\x34\x56\x56\x12\x12\x34\x34\x56\x78\x0d\xe7\x02\x93";
        let gray8 = b"\x78\x01\x01\x03\x00\xfc\xff\x00\x12\x34\x00\x5b\x00\x47";

        for (color, data, sample) in [
            (0, gray.as_slice(), b"\x12\x34".as_slice()),
            (2, rgb.as_slice(), b"\x12\x12\x23\x45\x56\x56".as_slice()),
        ] {
            let png = assemble(16, color, data, Some(sample));
            let error = match decode_verified_frame(&png, [2, 1]) {
                Err(error) => error,
                Ok(frame) => panic!(
                    "Admitted 16-bit tRNS color type {color}: alpha {:?}, expected [0, 255]",
                    frame
                        .data
                        .iter()
                        .map(|pixel| pixel >> 24)
                        .collect::<Vec<_>>()
                ),
            };
            assert!(error.contains("16-bit transparency"), "{error}");
            assert_eq!(scan_frame_png(png.as_slice(), [2, 1]), Err(error));
        }

        for (png, alpha) in [
            (assemble(16, 0, symmetric, Some(b"\x12\x12")), [0, 255]),
            (
                assemble(16, 2, symmetric_rgb, Some(b"\x12\x12\x34\x34\x56\x56")),
                [0, 255],
            ),
            (assemble(16, 0, gray, None), [255, 255]),
            (assemble(8, 0, gray8, Some(b"\0\x12")), [0, 255]),
        ] {
            let mut expected_digest = Sha256::new();
            expected_digest.update(&png);
            assert_eq!(
                scan_frame_png(png.as_slice(), [2, 1]).unwrap(),
                frame_digest(expected_digest.finalise())
            );
            let frame = decode_verified_frame(&png, [2, 1]).unwrap();
            assert_eq!(
                frame
                    .data
                    .iter()
                    .map(|pixel| pixel >> 24)
                    .collect::<Vec<_>>(),
                alpha
            );
        }
    }

    #[test]
    fn guest_png_rejects_inconsistent_palette_transparency_and_chunk_order() {
        let mut header = PNG[16..29].to_vec();
        header[9] = 3;
        let palette = png_chunk(b"PLTE", b"\xff\0\0");
        let second_palette = png_chunk(b"PLTE", b"\0\xff\0");
        let alpha = png_chunk(b"tRNS", b"\x80");
        let data = b"\x78\x9c\x63\x60\x00\x00\x00\x02\x00\x01";
        let idat = png_chunk(b"IDAT", data);
        let first_data = png_chunk(b"IDAT", &data[..5]);
        let second_data = png_chunk(b"IDAT", &data[5..]);
        let interposed = png_chunk(b"tEXt", b"Title\0example");
        let assemble = |header: &[u8], chunks: &[&[u8]]| {
            let mut bytes = PNG[..8].to_vec();
            bytes.extend_from_slice(&png_chunk(b"IHDR", header));
            for chunk in chunks {
                bytes.extend_from_slice(chunk);
            }
            bytes.extend_from_slice(&png_chunk(b"IEND", b""));
            bytes
        };

        for (chunks, pixel) in [
            (vec![palette.as_slice(), idat.as_slice()], 0xffff0000),
            (
                vec![palette.as_slice(), alpha.as_slice(), idat.as_slice()],
                0x80ff0000,
            ),
            (
                vec![
                    palette.as_slice(),
                    first_data.as_slice(),
                    second_data.as_slice(),
                ],
                0xffff0000,
            ),
        ] {
            let png = assemble(&header, &chunks);
            assert!(scan_frame_png(png.as_slice(), [1, 1]).is_ok());
            assert_eq!(decode_verified_frame(&png, [1, 1]).unwrap().data, [pixel]);
        }

        let incomplete = png_chunk(b"PLTE", b"\xff\0\0\0");
        let oversized_alpha = png_chunk(b"tRNS", b"\xff\x80");
        let mut invalid_header = header.clone();
        invalid_header[8] = 16;
        let rgba_header = &PNG[16..29];
        for (message, png) in [
            (
                "palette",
                assemble(&header, &[&palette, &second_palette, &idat]),
            ),
            ("palette", assemble(&header, &[&incomplete, &idat])),
            ("palette", assemble(&header, &[&idat, &palette])),
            (
                "transparency",
                assemble(&header, &[&alpha, &palette, &idat]),
            ),
            (
                "transparency",
                assemble(&header, &[&palette, &oversized_alpha, &idat]),
            ),
            (
                "transparency",
                assemble(&header, &[&palette, &alpha, &alpha, &idat]),
            ),
            (
                "transparency",
                assemble(&header, &[&palette, &idat, &alpha]),
            ),
            ("transparency", assemble(rgba_header, &[&alpha, &idat])),
            ("image data", assemble(&header, &[&palette])),
            (
                "image data",
                assemble(&header, &[&palette, &first_data, &interposed, &second_data]),
            ),
            ("IHDR", assemble(&invalid_header, &[&palette, &idat])),
        ] {
            let scan = scan_frame_png(png.as_slice(), [1, 1]).err();
            let decoded = decode_verified_frame(&png, [1, 1]).err();
            for failure in [&scan, &decoded] {
                assert!(
                    failure
                        .as_deref()
                        .is_some_and(|error| error.contains(message)),
                    "Expected {message} refusal, got {failure:?}"
                );
            }
        }
    }

    #[test]
    fn guest_png_itxt_keeps_required_fields_inside_the_chunk() {
        let with_text = |payload: &[u8]| png_with_chunk(&png_chunk(b"iTXt", payload));

        let plain = decode_verified_frame(TWO_PIXEL_PNG, [2, 1]).unwrap();
        let mut longest_keyword = vec![b'K'; 79];
        longest_keyword.extend_from_slice(b"\0\0\0\0\0");
        let mut across_scratch = b"Title\0\0\0en\0".to_vec();
        across_scratch.extend(std::iter::repeat_n(b'a', 8192));
        across_scratch.push(0);
        for (label, payload) in [
            ("empty optional fields", b"Title\0\0\0\0\0".as_slice()),
            ("longest keyword", longest_keyword.as_slice()),
            (
                "separator after the first scratch block",
                across_scratch.as_slice(),
            ),
        ] {
            let png = with_text(payload);
            assert_eq!(
                scan_frame_png(png.as_slice(), [2, 1]).unwrap(),
                frame_digest(sha256_hash(&png)),
                "{label}"
            );
            assert_eq!(
                decode_verified_frame(&png, [2, 1]).unwrap().data,
                plain.data,
                "{label}"
            );
        }

        let mut oversized_keyword = vec![b'K'; 80];
        oversized_keyword.extend_from_slice(b"\0\0\0\0\0");
        for (label, payload) in [
            ("empty keyword", b"\0\0\0\0\0".as_slice()),
            ("unterminated keyword", b"Title".as_slice()),
            ("oversized keyword", oversized_keyword.as_slice()),
            ("truncated fixed fields", b"Title\0\0".as_slice()),
            (
                "compressed text",
                b"Title\0\x01\0\0\0\x78\x9c\x03\0\0\0\0\x01".as_slice(),
            ),
            (
                "undefined compression flag",
                b"Title\0\x02\0\0\0plain".as_slice(),
            ),
            ("missing language separator", b"Title\0\0\0en".as_slice()),
            (
                "missing translation separator",
                b"Title\0\0\0en\0Title".as_slice(),
            ),
        ] {
            let png = with_text(payload);
            let scan = scan_frame_png(png.as_slice(), [2, 1]).err();
            let decode = decode_verified_frame(&png, [2, 1]).err();
            for error in [&scan, &decode] {
                assert!(
                    error
                        .as_deref()
                        .is_some_and(|message| message.contains("PNG iTXt")),
                    "{label}: expected iTXt refusal, got {error:?}"
                );
            }
        }
    }

    #[test]
    fn guest_frame_exif_orientation_refuses_same_size_mirror() {
        let plain = decode_verified_frame(TWO_PIXEL_PNG, [2, 1]).unwrap();
        let png = png_with_chunk(EXIF_MIRROR);
        let mirror = ImageBuffer::from_png(&png).unwrap();
        assert_eq!([mirror.width, mirror.height], [2, 1]);
        assert_ne!(plain.data[0], plain.data[1]);
        assert_eq!(mirror.data, [plain.data[1], plain.data[0]]);
        let scan_error = scan_frame_png(png.as_slice(), [2, 1]).err();
        let decode_error = decode_verified_frame(&png, [2, 1]).err();
        assert!(
            matches!((&scan_error, &decode_error), (Some(scan), Some(decode))
                if scan.contains("EXIF") && decode.contains("EXIF")),
            "mirrored frame validation: scan={scan_error:?}, decode={decode_error:?}"
        );
    }

    #[test]
    fn guest_frame_exif_orientation_refuses_rotation_before_decode() {
        let png = png_with_chunk(EXIF_ROTATE);
        let rotated = ImageBuffer::from_png(&png).unwrap();
        assert_eq!([rotated.width, rotated.height], [1, 2]);
        let scan_error = scan_frame_png(png.as_slice(), [2, 1]).err();
        let decode_error = decode_verified_frame(&png, [2, 1]).err();
        assert!(
            matches!((&scan_error, &decode_error), (Some(scan), Some(decode))
                if scan.contains("EXIF") && decode.contains("EXIF")),
            "rotated frame validation: scan={scan_error:?}, decode={decode_error:?}"
        );
    }

    #[test]
    fn guest_png_chunk_type_requires_ascii_letters_in_both_paths() {
        let plain = decode_verified_frame(TWO_PIXEL_PNG, [2, 1]).unwrap();
        for kind in [b"vpAg", b"vpag"] {
            let png = png_with_chunk(&png_chunk(kind, b"x"));
            assert!(scan_frame_png(png.as_slice(), [2, 1]).is_ok());
            assert_eq!(
                decode_verified_frame(&png, [2, 1]).unwrap().data,
                plain.data
            );
        }
        for kind in [b"v1Ag", b"vp\0g", b"vpA\x80", b"\x81pAg"] {
            let png = png_with_chunk(&png_chunk(kind, b"x"));
            let scan = scan_frame_png(png.as_slice(), [2, 1]).err();
            let decode = decode_verified_frame(&png, [2, 1]).err();
            assert!(
                matches!((scan, decode), (Some(scan), Some(decode))
                    if scan.contains("chunk type") && decode.contains("chunk type")),
                "{kind:?} did not receive the chunk type refusal"
            );
        }
    }

    #[test]
    fn guest_png_chunk_policy_preserves_ancillary_and_refuses_unknown_critical() {
        // The two chunks have the same payload and correct CRCs.
        let ancillary = png_with_chunk(b"\x00\x00\x00\x01vpAgx\xde\xb5\xa1w");
        let critical = png_with_chunk(b"\x00\x00\x00\x01VpAgx\x1ft\x8es");

        let admitted = decode_verified_frame(&ancillary, [2, 1]).unwrap();
        let plain = decode_verified_frame(TWO_PIXEL_PNG, [2, 1]).unwrap();
        assert_eq!(admitted.data, plain.data);
        let mut digest = Sha256::new();
        digest.update(&ancillary);
        assert_eq!(
            scan_frame_png(ancillary.as_slice(), [2, 1]).unwrap(),
            frame_digest(digest.finalise())
        );

        let decoder_error = ImageBuffer::from_png(&critical).err().unwrap().to_string();
        assert!(decoder_error.contains("unknown but deemed necessary"));
        let scan_error = scan_frame_png(critical.as_slice(), [2, 1]).err();
        let decode_error = decode_verified_frame(&critical, [2, 1]).err();
        assert!(
            matches!((&scan_error, &decode_error), (Some(scan), Some(decode))
                if scan.contains("unknown critical") && decode.contains("unknown critical")),
            "critical chunk validation: scan={scan_error:?}, decode={decode_error:?}"
        );
    }

    #[test]
    fn guest_png_gamma_requires_exact_length_in_both_paths() {
        // CRC-correct chunks with three, five, and the specified four data bytes.
        for chunk in [
            b"\x00\x00\x00\x03\x67\x41\x4d\x41\x00\xb1\x8f\x14\x6b\xd6\x34".as_slice(),
            b"\x00\x00\x00\x05\x67\x41\x4d\x41\x00\x00\xb1\x8f\x00\xa2\x63\xe7\x63".as_slice(),
        ] {
            let png = png_with_chunk(chunk);
            let scan_error = scan_frame_png(png.as_slice(), [2, 1]).err();
            let decode_error = decode_verified_frame(&png, [2, 1]).err();
            assert!(
                matches!((&scan_error, &decode_error), (Some(scan), Some(decode))
                    if scan.contains("gAMA") && decode.contains("gAMA")),
                "gAMA length: scan={scan_error:?}, decode={decode_error:?}"
            );
        }

        let png =
            png_with_chunk(b"\x00\x00\x00\x04\x67\x41\x4d\x41\x00\x00\xb1\x8f\x0b\xfc\x61\x05");
        let plain = decode_verified_frame(TWO_PIXEL_PNG, [2, 1]).unwrap();
        assert_eq!(
            decode_verified_frame(&png, [2, 1]).unwrap().data,
            plain.data
        );
        let mut digest = Sha256::new();
        digest.update(&png);
        assert_eq!(
            scan_frame_png(png.as_slice(), [2, 1]).unwrap(),
            frame_digest(digest.finalise())
        );
    }

    #[test]
    fn frame_inflated_extent_accepts_split_packed_adam7() {
        let header = b"\x00\x00\x00\x05\x00\x00\x00\x05\x04\x00\x00\x00\x01";
        // This 5 x 5 grayscale PNG has 27 packed sample and filter bytes in seven passes.
        let compressed = b"\x78\x01\x01\x1b\x00\xe4\xff\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x1b\x00\x01";
        let png = [
            &PNG[..8],
            &png_chunk(b"IHDR", header),
            &png_chunk(b"IDAT", b""),
            &png_chunk(b"IDAT", &compressed[..compressed.len() - 1]),
            &png_chunk(b"IDAT", &[compressed[compressed.len() - 1], 0, 0]),
            &PNG[PNG.len() - 12..],
        ]
        .concat();
        assert_eq!(frame_scanline_extent(&png, [5, 5]), 27);
        let image = decode_verified_frame(&png, [5, 5]).unwrap();
        assert_eq!((image.width, image.height, image.data.len()), (5, 5, 25));

        let upper = [&PNG[..24], &[16, 6, 0, 0, 0]].concat();
        assert_eq!(
            frame_scanline_extent(&upper, [4096, 4096]),
            128 * 1024 * 1024 + 4096
        );
    }

    #[test]
    fn frame_loaders_require_exact_png_inflated_extent() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("extent.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("extent.png");
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, None),
            Ok(Some(_))
        ));
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, Some(DIGEST)),
            Ok(None)
        ));
        assert_eq!(Peer::load_screenshot(&fixture.0, &result).unwrap(), PNG);
        let mut resized = result.clone();
        add_resize_status(&mut resized, &fixture.0, [1.0, 1.0], 1.0);
        assert!(matches!(
            Peer::load_resize(&fixture.0, &resized, [1, 1]),
            Ok(Reply::Frame(..))
        ));

        // A valid zlib stream contains the same scanline followed by one surplus byte.
        let compressed = b"\x78\x01\x01\x06\x00\xf9\xff\x00\x33\x33\x33\xff\x00\x04\x68\x01\x99";
        let png = [
            &PNG[..33],
            &png_chunk(b"IDAT", compressed),
            &PNG[PNG.len() - 12..],
        ]
        .concat();
        let digest = frame_digest(sha256_hash(&png));
        result
            .as_object_mut()
            .unwrap()
            .insert("sha256".into(), digest.into());
        fs::write(&path, &png).unwrap();
        fs::write(path.with_extension("json"), result.serialize_json()).unwrap();

        let preview_refused = Peer::load_frame(&fixture.0, &result, None, None).is_err();
        let screenshot_refused = Peer::load_screenshot(&fixture.0, &result).is_err();
        add_resize_status(&mut result, &fixture.0, [1.0, 1.0], 1.0);
        let resize_unverified = matches!(
            Peer::load_resize(&fixture.0, &result, [1, 1]),
            Ok(Reply::ResizeReadbackUnavailable { error, .. }) if is_outcome_unknown(&error)
        );
        assert!(
            preview_refused && screenshot_refused && resize_unverified,
            "surplus inflated data: preview_refused={preview_refused}, screenshot_refused={screenshot_refused}, resize_unverified={resize_unverified}"
        );
    }

    #[test]
    fn frame_loaders_check_indexed_samples_in_short_palettes() {
        let indexed_png = |pixels: [u32; 2], bit_depth, interlaced, compressed: &[u8]| {
            let [width, height] = pixels.map(u32::to_be_bytes);
            let header = [
                &width[..],
                &height,
                &[bit_depth, 3, 0, 0, u8::from(interlaced)],
            ]
            .concat();
            [
                &PNG[..8],
                &png_chunk(b"IHDR", &header),
                &png_chunk(b"PLTE", b"\xff\0\0\0\xff\0"),
                &png_chunk(b"IDAT", compressed),
                &png_chunk(b"IEND", b""),
            ]
            .concat()
        };
        // Up reconstructs [0, 1] from the previous row [1, 0].
        let prior_row = indexed_png(
            [2, 2],
            8,
            false,
            b"\x78\x01\x01\x06\x00\xf9\xff\x00\x01\x00\x02\xff\x01\x02\x10\x01\x04",
        );
        assert_eq!(
            decode_verified_frame(&prior_row, [2, 2]).unwrap().data,
            [0xff00ff00, 0xffff0000, 0xffff0000, 0xff00ff00],
        );
        // A real sample in each 4-bit Adam7 pass must use a fresh above row.
        // The low nibble 0xf is padding on the one-sample passes.
        let adam7 = indexed_png(
            [2, 2],
            4,
            true,
            b"\x78\x01\x01\x06\x00\xf9\xff\x00\x1f\x02\x0f\x02\x10\x00\xea\x00\x43",
        );
        assert_eq!(
            decode_verified_frame(&adam7, [2, 2]).unwrap().data,
            [0xff00ff00, 0xffff0000, 0xff00ff00, 0xffff0000],
        );

        // All filters must check the decoded sample, not the filtered byte.
        for (selector, valid, invalid) in [
            (0, [0x00, 0x01, 0x01, 0x00], [0x00, 0x01, 0x02, 0x00]),
            (1, [0x00, 0x01, 0x00, 0xff], [0x00, 0x01, 0x01, 0xfe]),
            (2, [0xff, 0x01, 0x00, 0xff], [0xff, 0x01, 0x01, 0xff]),
            (3, [0x00, 0x01, 0x00, 0xff], [0x00, 0x01, 0x01, 0xff]),
            (4, [0xff, 0x01, 0x00, 0xff], [0xff, 0x01, 0x01, 0xfe]),
        ] {
            for (encoded, accepted) in [(valid, true), (invalid, false)] {
                let mut rows = [0, 1, 0, 1, 1, selector, 0, 0, 0, 0];
                rows[6..].copy_from_slice(&encoded);
                let result =
                    verify_indexed_png_samples(&mut rows, std::iter::once((4, 2, 5)), 8, 2);
                assert_eq!(result.is_ok(), accepted, "filter {selector}");
                if accepted {
                    assert_eq!(rows[6..], [0, 1, 1, 0]);
                }
            }
        }

        let fixture = Fixture::new();
        let mut result = fixture.capture("palette.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("palette.png");
        // Both indexed PNGs are complete and have valid wire bytes and receipt
        // digests. Only index 2 is outside their two-entry PLTE.
        for (compressed, valid) in [
            (
                b"\x78\x01\x01\x02\x00\xfd\xff\x00\x01\x00\x03\x00\x02",
                true,
            ),
            (
                b"\x78\x01\x01\x02\x00\xfd\xff\x00\x02\x00\x04\x00\x03",
                false,
            ),
        ] {
            let png = indexed_png([1, 1], 8, false, compressed);
            let digest = frame_digest(sha256_hash(&png));
            result
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), digest.into());
            fs::write(&path, &png).unwrap();
            fs::write(path.with_extension("json"), result.serialize_json()).unwrap();
            let preview = Peer::load_frame(&fixture.0, &result, None, None);
            let screenshot = Peer::load_screenshot(&fixture.0, &result);
            let mut resized = result.clone();
            add_resize_status(&mut resized, &fixture.0, [1.0, 1.0], 1.0);
            let resize = Peer::load_resize(&fixture.0, &resized, [1, 1]);
            if valid {
                assert!(matches!(preview, Ok(Some((_, image))) if image.data == [0xff00ff00]));
                assert_eq!(screenshot.unwrap(), png);
                assert!(matches!(resize, Ok(Reply::Frame(..))));
            } else {
                let preview_refused = matches!(preview, Err(error) if error.contains("palette"));
                let screenshot_refused =
                    matches!(screenshot, Err(error) if error.contains("palette"));
                let resize_unverified = matches!(resize,
                    Ok(Reply::ResizeReadbackUnavailable { error, .. })
                        if is_outcome_unknown(&error) && error.contains("palette")
                );
                assert!(
                    preview_refused && screenshot_refused && resize_unverified,
                    "invalid palette index: preview_refused={preview_refused}, screenshot_refused={screenshot_refused}, resize_unverified={resize_unverified}"
                );
            }
        }
    }

    #[test]
    fn guest_png_crc_rejects_matching_receipt_for_corrupted_chunk() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("crc.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("crc.png");
        let original = [
            &PNG[..33],
            b"\x00\x00\x00\x01vpAgx\xde\xb5\xa1w",
            &PNG[33..],
        ]
        .concat();

        for (kind, crc_byte) in [
            ("valid", None),
            ("IHDR", Some(32)),
            ("vpAg", Some(45)),
            ("IDAT", Some(original.len() - 13)),
            ("IEND", Some(original.len() - 1)),
        ] {
            let mut png = original.clone();
            if let Some(offset) = crc_byte {
                png[offset] ^= 1;
            }
            let digest = frame_digest(sha256_hash(&png));
            result
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), digest.clone().into());
            fs::write(&path, &png).unwrap();
            fs::write(path.with_extension("json"), result.serialize_json()).unwrap();

            let cached = Peer::load_frame(&fixture.0, &result, None, Some(&digest));
            let decoded = Peer::load_frame(&fixture.0, &result, None, None);
            let screenshot = Peer::load_screenshot(&fixture.0, &result);
            if crc_byte.is_none() {
                assert!(matches!(cached, Ok(None)));
                assert!(matches!(decoded, Ok(Some(_))));
                assert_eq!(screenshot.unwrap(), png);
            } else {
                for (route, error) in [
                    ("cached preview", cached.err()),
                    ("new preview", decoded.err()),
                    ("screenshot", screenshot.err()),
                ] {
                    assert!(
                        error
                            .as_deref()
                            .is_some_and(|error| error.contains("PNG chunk checksum")),
                        "{route} accepted an invalid {kind} checksum or failed for another reason: {error:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn guest_png_chunk_policy_refuses_duplicate_header_in_both_paths() {
        let duplicate = png_with_chunk(&TWO_PIXEL_PNG[8..33]);
        let decoder_error = ImageBuffer::from_png(&duplicate).err().unwrap().to_string();
        assert!(decoder_error.contains("Multiple IHDR"));
        let scan_error = scan_frame_png(duplicate.as_slice(), [2, 1]).err();
        let decode_error = decode_verified_frame(&duplicate, [2, 1]).err();
        assert!(
            matches!((&scan_error, &decode_error), (Some(scan), Some(decode))
                if scan.contains("second IHDR") && decode.contains("second IHDR")),
            "duplicate header validation: scan={scan_error:?}, decode={decode_error:?}"
        );
    }

    #[test]
    fn decoder_refuses_animation_compressed_metadata_and_out_of_buffer_chunks() {
        let mut png = PNG.to_vec();
        let original = png.clone();
        for (kind, reason) in [
            (b"acTL", "Animated PNG"),
            (b"fcTL", "Animated PNG"),
            (b"fdAT", "Animated PNG"),
            (b"iCCP", "Compressed PNG metadata"),
            (b"zTXt", "Compressed PNG metadata"),
        ] {
            png.clone_from(&original);
            // Chunk payload and CRC are immaterial: refusal precedes parsing either.
            let mut chunk = [0_u8; 12];
            chunk[4..8].copy_from_slice(kind);
            png.splice(33..33, chunk);
            assert!(
                matches!(decode_verified_frame(&png, [1, 1]), Err(error) if error.contains(reason))
            );
        }
        png.clone_from(&original);
        png[33..37].copy_from_slice(&u32::MAX.to_be_bytes());
        assert!(matches!(
            decode_verified_frame(&png, [1, 1]),
            Err(error) if error.contains("exceeds the admitted input")
        ));
    }

    #[test]
    fn oversized_encoded_frame_is_rejected_before_hashing_or_decoding() {
        let fixture = Fixture::new();
        let result = fixture.capture("large.png", fixture.0.pid);
        let file = fs::OpenOptions::new()
            .write(true)
            .open(fixture.0.artifacts.join("large.png"))
            .unwrap();
        file.set_len(MAX_PNG_BYTES + 1).unwrap();
        drop(file);
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, None),
            Err(error) if error.contains("bounded regular file")
        ));
    }

    #[test]
    fn same_digest_preview_propagates_verified_control_downgrade() {
        let mut fixture = Fixture::new();
        fixture.0.owner = false;
        let mut result = fixture.capture("preview.png", fixture.0.pid);
        let fields = result.as_object_mut().unwrap();
        fields.insert("human_view_resize".into(), false.into());
        fields.insert("human_view_control".into(), false.into());
        assert!(matches!(
            Peer::load_preview(&fixture.0, &result, None, Some(DIGEST)),
            Ok(Reply::PreviewDowngraded {
                frame: None,
                resize_allowed: false,
                verified_resize: false,
                recording: None
            })
        ));

        fs::write(fixture.0.artifacts.join("preview.png"), REPLACEMENT).unwrap();
        assert!(Peer::load_preview(&fixture.0, &result, None, Some(DIGEST)).is_err());
    }

    #[test]
    fn preview_remains_readable_when_resize_permission_and_mapping_change() {
        let mut fixture = Fixture::new();
        fixture.0.owner = false;
        let mut result = fixture.capture("preview.png", fixture.0.pid);
        let fields = result.as_object_mut().unwrap();
        fields.insert("human_view_resize".into(), false.into());
        fields.insert("human_view_control".into(), false.into());
        fields.insert(
            "layout_size".into(),
            JsonValue::Array(vec![1.0.into(), 1.0.into()]),
        );
        fields.insert("dpi".into(), 1.0.into());

        let previous = Some((
            ResizeGeometry {
                requested: [1, 1],
                layout: [1.0, 1.0],
                dpi: 1.25,
            },
            [1, 1],
        ));
        assert!(matches!(
            Peer::load_preview(&fixture.0, &result, previous, Some(DIGEST)),
            Ok(Reply::PreviewDowngraded {
                frame: None,
                resize_allowed: false,
                verified_resize: false,
                recording: None
            })
        ));
        assert!(matches!(
            Peer::load_preview(&fixture.0, &result, previous, None),
            Ok(Reply::PreviewDowngraded {
                frame: Some((frame, _)),
                resize_allowed: false,
                verified_resize: false,
                recording: None,
            }) if frame.resize.is_none() && frame.sha256 == DIGEST
        ));

        let mut wrong = result.clone();
        wrong
            .as_object_mut()
            .unwrap()
            .insert("w".into(), (fixture.0.window + 1).into());
        assert!(Peer::load_preview(&fixture.0, &wrong, previous, Some(DIGEST)).is_err());
        fs::write(fixture.0.artifacts.join("preview.png"), REPLACEMENT).unwrap();
        assert!(Peer::load_preview(&fixture.0, &result, previous, Some(DIGEST)).is_err());
    }

    #[test]
    fn verified_preview_mapping_change_is_not_a_transport_error() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("preview.png", fixture.0.pid);
        let fields = result.as_object_mut().unwrap();
        fields.insert(
            "layout_size".into(),
            JsonValue::Array(vec![1.0.into(), 1.0.into()]),
        );
        fields.insert("dpi".into(), 1.0.into());
        let previous = Some((
            ResizeGeometry {
                requested: [2, 1],
                layout: [2.0, 1.0],
                dpi: 1.0,
            },
            [2, 1],
        ));
        let verify = |session, result: &JsonValue| {
            Peer::load_preview(session, result, previous, Some(DIGEST))
        };
        assert!(matches!(
            verify(&fixture.0, &result),
            Ok(Reply::PreviewMappingChanged { session, requested: [2, 1] })
                if session == fixture.0
        ));
        for (field, wrong_value) in [
            ("app_id", "other-app".into()),
            ("pid", (fixture.0.pid + 1).into()),
            ("w", (fixture.0.window + 1).into()),
            ("dpi", 0.0.into()),
        ] {
            let mut wrong = result.clone();
            wrong
                .as_object_mut()
                .unwrap()
                .insert(field.into(), wrong_value);
            assert!(verify(&fixture.0, &wrong).is_err(), "{field}");
        }
        let mut participant = fixture.0.clone();
        participant.owner = false;
        let mut downgraded = result.clone();
        downgraded
            .as_object_mut()
            .unwrap()
            .insert("human_view_control".into(), false.into());
        assert!(verify(&participant, &downgraded).is_err());
        fs::write(fixture.0.artifacts.join("preview.png"), REPLACEMENT).unwrap();
        assert!(verify(&fixture.0, &result).is_err());
    }

    #[test]
    fn preview_hash_cannot_reuse_stale_layout_or_dpi() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("preview.png", fixture.0.pid);
        let geometry = ResizeGeometry {
            requested: [1, 1],
            layout: [1.0, 1.0],
            dpi: 1.0,
        };
        let previous = Some((geometry, [1, 1]));
        let verify =
            |result: &JsonValue| Peer::load_preview(&fixture.0, result, previous, Some(DIGEST));
        assert!(matches!(
            verify(&result),
            Err(error) if error.contains("STALE_GEOMETRY")
        ));
        let fields = result.as_object_mut().unwrap();
        fields.insert(
            "layout_size".into(),
            JsonValue::Array(vec![1.0.into(), 1.0.into()]),
        );
        fields.insert("dpi".into(), 1.0.into());
        assert!(matches!(
            verify(&result),
            Ok(Reply::PreviewUnchanged { .. })
        ));
        result
            .as_object_mut()
            .unwrap()
            .insert("dpi".into(), 2.0.into());
        assert!(matches!(
            verify(&result),
            Ok(Reply::PreviewMappingChanged { session, requested: [1, 1] })
                if session == fixture.0
        ));
        let fields = result.as_object_mut().unwrap();
        fields.insert("dpi".into(), 1.0.into());
        fields.insert(
            "layout_size".into(),
            JsonValue::Array(vec![0.5.into(), 1.0.into()]),
        );
        assert!(matches!(
            verify(&result),
            Ok(Reply::PreviewMappingChanged { session, requested: [1, 1] })
                if session == fixture.0
        ));
        assert!(matches!(
            Peer::load_preview(
                &fixture.0,
                &fixture.capture("read-only.png", fixture.0.pid),
                None,
                Some(DIGEST)
            ),
            Ok(Reply::PreviewUnchanged { .. })
        ));
    }

    #[test]
    fn frame_paths_bound_total_png_chunks() {
        let plain = decode_verified_frame(PNG, [1, 1]).unwrap();
        let fixture = Fixture::new();
        let path = fixture.0.artifacts.join("chunk-count.png");
        let mut result = fixture.capture("chunk-count.png", fixture.0.pid);
        let ancillary = b"\x00\x00\x00\x01vpAgx\xde\xb5\xa1w";

        // PNG contains IHDR, IDAT, and IEND.
        for (extra_chunks, accepted) in [(4093, true), (4094, false)] {
            let png = [&PNG[..33], &ancillary.repeat(extra_chunks), &PNG[33..]].concat();
            let digest = frame_digest(sha256_hash(&png));
            result
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), digest.clone().into());
            fs::write(&path, &png).unwrap();
            fs::write(path.with_extension("json"), result.serialize_json()).unwrap();

            let cached = Peer::load_frame(&fixture.0, &result, None, Some(&digest));
            let new_frame = Peer::load_frame(&fixture.0, &result, None, None);
            let screenshot = Peer::load_screenshot(&fixture.0, &result);
            if accepted {
                assert!(matches!(cached, Ok(None)));
                let (frame, decoded) = new_frame.unwrap().unwrap();
                assert_eq!(frame.sha256, digest);
                assert_eq!(decoded.data, plain.data);
                assert_eq!(screenshot.unwrap(), png);
            } else {
                for error in [cached.err(), new_frame.err(), screenshot.err()] {
                    assert!(
                        error
                            .as_deref()
                            .is_some_and(|error| error.contains("PNG chunk count")),
                        "expected a chunk count refusal, got {error:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn frame_paths_bound_combined_png_text_chunk_count_and_payload() {
        const TEXT: &[u8] = b"\0\0\0\x0ftEXtComment\0Example\x33\xbb\x24\xb5";
        const INTERNATIONAL: &[u8] = b"\0\0\0\x11iTXtTitle\0\0\0\0\0Example\x4e\x31\xa3\x2d";

        fn padded_comment(kind: &[u8; 4], prefix: &[u8], size: u32, crc: u32) -> Vec<u8> {
            let mut chunk = size.to_be_bytes().to_vec();
            chunk.extend_from_slice(kind);
            chunk.extend_from_slice(prefix);
            chunk.resize(8 + size as usize, b'a');
            chunk.extend_from_slice(&crc.to_be_bytes());
            chunk
        }

        let count_boundary = [TEXT, INTERNATIONAL].concat().repeat(32);
        let count_extra = [count_boundary.as_slice(), TEXT].concat();
        let wide_text = padded_comment(b"tEXt", b"Comment\0", 32768, 0xb29bff13);
        let wide_international = padded_comment(b"iTXt", b"Title\0\0\0\0\0", 32768, 0xe71f8d76);
        let wide_extra = padded_comment(b"iTXt", b"Title\0\0\0\0\0", 32769, 0x513675c7);
        let byte_boundary = [wide_text.as_slice(), &wide_international].concat();
        let byte_extra = [wide_text.as_slice(), &wide_extra].concat();
        let plain = decode_verified_frame(PNG, [1, 1]).unwrap();
        let fixture = Fixture::new();
        let path = fixture.0.artifacts.join("text-metadata.png");
        let mut result = fixture.capture("text-metadata.png", fixture.0.pid);

        for (label, chunks, accepted) in [
            ("count at limit", count_boundary, true),
            ("count above limit", count_extra, false),
            ("payload at limit", byte_boundary, true),
            ("payload above limit", byte_extra, false),
        ] {
            let png = [&PNG[..33], chunks.as_slice(), &PNG[33..]].concat();
            let digest = frame_digest(sha256_hash(&png));
            result
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), digest.clone().into());
            fs::write(&path, &png).unwrap();
            fs::write(path.with_extension("json"), result.serialize_json()).unwrap();

            let cached = Peer::load_frame(&fixture.0, &result, None, Some(&digest));
            let new_frame = Peer::load_frame(&fixture.0, &result, None, None);
            let screenshot = Peer::load_screenshot(&fixture.0, &result);
            if accepted {
                assert!(matches!(cached, Ok(None)), "{label}");
                let (frame, decoded) = new_frame.unwrap().unwrap();
                assert_eq!(frame.sha256, digest, "{label}");
                assert_eq!(decoded.data, plain.data, "{label}");
                assert_eq!(screenshot.unwrap(), png, "{label}");
            } else {
                for error in [cached.err(), new_frame.err(), screenshot.err()] {
                    assert!(
                        error
                            .as_deref()
                            .is_some_and(|error| error.contains("PNG text metadata")),
                        "{label}: expected a text budget refusal, got {error:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn unchanged_preview_checks_full_stream_without_buffering_frame() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("stream.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("stream.png");
        let mut png = PNG[..33].to_vec();
        let text = b"Comment\0";
        png.extend_from_slice(&((text.len() + 18_000) as u32).to_be_bytes());
        png.extend_from_slice(b"tEXt");
        png.extend_from_slice(text);
        png.resize(png.len() + 18_000, b's');
        let checksum_offset = png.len();
        png.extend_from_slice(&0xee7b03d4_u32.to_be_bytes());
        png.extend_from_slice(&PNG[33..]);
        assert!(ImageBuffer::from_png(&png).is_ok());
        let expected = "644d4b5aa4fb36c77afbf0a6fd27c71bb587c51284829d16cfe86b7f0c9bda48";
        assert_eq!(scan_frame_png(png.as_slice(), [1, 1]).unwrap(), expected);
        result
            .as_object_mut()
            .unwrap()
            .insert("sha256".into(), expected.into());
        fs::write(path.with_extension("json"), result.serialize_json()).unwrap();
        fs::write(&path, &png).unwrap();
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, Some(expected)),
            Ok(None)
        ));
        png[17_000] = b't';
        // Keep the chunk valid to exercise the independent SHA-256 receipt check.
        png[checksum_offset..checksum_offset + 4].copy_from_slice(&0xc750_f811_u32.to_be_bytes());
        fs::write(&path, &png).unwrap();
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, Some(expected)),
            Err(error) if error.contains("verified digest")
        ));
        png.truncate(png.len() - 1);
        assert!(scan_frame_png(png.as_slice(), [1, 1]).is_err());
    }

    #[test]
    fn frame_receipts_require_known_process_birth_before_opening_png() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("preview.png", fixture.0.pid);
        let path = fixture.0.artifacts.join("preview.png");
        let receipt_path = path.with_extension("json");
        let receipt = parse_reply(&fs::read(&receipt_path).unwrap()).unwrap();
        result.as_object_mut().unwrap().remove("app_birth_utc");
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, None),
            Ok(Some(_))
        ));
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, Some(DIGEST)),
            Ok(None)
        ));
        assert_eq!(Peer::load_screenshot(&fixture.0, &result).unwrap(), PNG);

        for observed in [
            Some("2026-11-07T07:02:42.3335100Z".into()),
            Some(JsonValue::Null),
            None,
        ] {
            let mut altered = receipt.clone();
            let fields = altered.as_object_mut().unwrap();
            if let Some(observed) = observed {
                fields.insert("app_birth_utc".into(), observed);
            } else {
                fields.remove("app_birth_utc");
            }
            fs::write(&receipt_path, altered.serialize_json()).unwrap();
            for previous in [None, Some(DIGEST)] {
                assert!(matches!(
                    Peer::load_frame(&fixture.0, &result, None, previous),
                    Err(error) if error.contains("process birth")
                ));
            }
            assert!(matches!(
                Peer::load_screenshot(&fixture.0, &result),
                Err(error) if error.contains("process birth")
            ));
        }
        // Absent birth remains usable when the admitted session itself has no such value.
        let mut legacy = fixture.0.clone();
        legacy.birth = None;
        assert!(matches!(
            Peer::load_frame(&legacy, &result, None, None),
            Ok(Some(_))
        ));
        // The time mismatch must be diagnosed even when the file cannot be opened.
        fs::remove_file(path).unwrap();
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, None),
            Err(error) if error.contains("process birth")
        ));
    }

    #[test]
    fn preview_requires_a_matching_process_receipt() {
        let fixture = Fixture::new();
        let result = fixture.capture("preview.png", fixture.0.pid + 1);
        assert!(Peer::load_frame(&fixture.0, &result, None, None).is_err());
        fs::remove_file(fixture.0.artifacts.join("preview.json")).unwrap();
        assert!(Peer::load_frame(&fixture.0, &result, None, None).is_err());
    }

    pub(super) fn add_resize_status(
        result: &mut JsonValue,
        session: &Session,
        points: [f64; 2],
        dpi: f64,
    ) {
        let layout = JsonValue::Array(points.into_iter().map(JsonValue::from).collect());
        let pixels = JsonValue::Array(vec![1_u64.into(), 1_u64.into()]);
        let fields = result.as_object_mut().unwrap();
        fields.remove("pid");
        fields.insert("code".into(), "RESIZED".into());
        fields.insert("effect".into(), "VERIFIED".into());
        fields.insert("operation_state".into(), "APPLIED".into());
        fields.insert("layout_size".into(), layout.clone());
        fields.insert("dpi".into(), dpi.into());
        fields.insert(
            "status".into(),
            object([
                ("pid", session.pid.into()),
                (
                    "w",
                    JsonValue::Array(vec![object([
                        ("i", session.window.into()),
                        ("sz", layout),
                        ("px", pixels),
                        ("dpi", dpi.into()),
                    ])]),
                ),
            ]),
        );
    }

    #[test]
    fn decoded_resize_readback_failure_preserves_unknown_for_explicit_recovery() {
        let fixture = Fixture::new();
        let response = fixture.undecodable_resize();
        assert!(matches!(
            Peer::load_resize(&fixture.0, &response, [1, 1]),
            Ok(Reply::ResizeReadbackUnavailable { session, error, recording: None })
                if session == fixture.0 && is_outcome_unknown(&error) && error.contains("PNG decode")
        ));

        for (field, value) in [
            ("code", "UNCHANGED"),
            ("app_id", "wrong-app"),
            ("sha256", "wrong"),
        ] {
            let mut invalid = response.clone();
            invalid
                .as_object_mut()
                .unwrap()
                .insert(field.into(), value.into());
            assert!(
                Peer::load_resize(&fixture.0, &invalid, [1, 1]).is_err(),
                "{field} must not arm resize readback recovery"
            );
        }
        let mut wrong_window = response.clone();
        wrong_window
            .as_object_mut()
            .unwrap()
            .insert("w".into(), 9_u64.into());
        assert!(Peer::load_resize(&fixture.0, &wrong_window, [1, 1]).is_err());

        let mut wrong_receipt = fixture.capture("foreign.png", fixture.0.pid + 1);
        add_resize_status(&mut wrong_receipt, &fixture.0, [1.0, 1.0], 1.0);
        assert!(Peer::load_resize(&fixture.0, &wrong_receipt, [1, 1]).is_err());
    }

    #[test]
    fn resize_accepts_both_verified_results_and_refuses_inconsistent_completion() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("resize.png", fixture.0.pid);
        add_resize_status(&mut result, &fixture.0, [1.0, 1.0], 1.0);
        for code in ["RESIZED", "UNCHANGED"] {
            result
                .as_object_mut()
                .unwrap()
                .insert("code".into(), code.into());
            assert!(matches!(
                Peer::load_resize(&fixture.0, &result, [1, 1]),
                Ok(Reply::Frame(..))
            ));
        }

        for (field, replacement) in [
            ("code", None),
            ("code", Some("OUTCOME_UNKNOWN")),
            ("effect", None),
            ("effect", Some("NOT_VERIFIED")),
            ("operation_state", None),
            ("operation_state", Some("OUTCOME_UNKNOWN")),
            ("operation_state", Some("DISPATCHED")),
            ("operation_state", Some("RUNNING")),
        ] {
            let mut contradictory = result.clone();
            let fields = contradictory.as_object_mut().unwrap();
            match replacement {
                Some(value) => {
                    fields.insert(field.into(), value.into());
                }
                None => {
                    fields.remove(field);
                }
            }
            assert!(
                matches!(Peer::load_resize(&fixture.0, &contradictory, [1, 1]),
                    Err(error) if error.contains("OUTCOME_UNKNOWN")),
                "resize released frame with {field}={replacement:?}"
            );
        }
    }

    #[test]
    fn resize_native_ack_requires_exact_dimensions_when_present() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("resize.png", fixture.0.pid);
        add_resize_status(&mut result, &fixture.0, [1.0, 1.0], 1.0);
        for (code, acknowledgement, valid) in [
            ("RESIZED", None, true),
            ("UNCHANGED", None, true),
            ("RESIZED", Some(r#"{"resize":[1,1],"ok":1}"#), true),
            ("RESIZED", Some(r#"{"resize":[1.0,1.0]}"#), true),
            ("UNCHANGED", Some("null"), true),
            ("RESIZED", Some(r#"{"resize":[1,2]}"#), false),
            ("RESIZED", Some(r#"{"resize":[true,1]}"#), false),
            ("RESIZED", Some(r#"{"resize":[1,1,1]}"#), false),
            ("RESIZED", Some("null"), false),
            ("UNCHANGED", Some(r#"{"resize":[1,1]}"#), false),
            ("UNCHANGED", Some("false"), false),
        ] {
            let fields = result.as_object_mut().unwrap();
            fields.insert("code".into(), code.into());
            if let Some(acknowledgement) = acknowledgement {
                fields.insert(
                    "native_ack".into(),
                    JsonValue::deserialize_json_strict(acknowledgement).unwrap(),
                );
            } else {
                fields.remove("native_ack");
            }
            let reply = Peer::load_resize(&fixture.0, &result, [1, 1]);
            if valid {
                assert!(
                    matches!(reply, Ok(Reply::Frame(..))),
                    "{code} {acknowledgement:?}"
                );
            } else {
                assert!(
                    matches!(reply, Err(error) if is_outcome_unknown(&error)),
                    "{code} {acknowledgement:?} was accepted"
                );
            }
        }
    }

    #[test]
    fn retained_screenshot_checks_a_present_reply_digest() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("screenshot.png", fixture.0.pid);
        let fields = result.as_object_mut().unwrap();
        fields.remove("app_id");
        fields.remove("pid");
        let verify = |result: &JsonValue| Peer::load_screenshot(&fixture.0, result);
        assert_eq!(verify(&result).unwrap(), PNG);

        result
            .as_object_mut()
            .unwrap()
            .insert("sha256".into(), "0".repeat(64).into());
        assert!(matches!(
            verify(&result),
            Err(error) if error.contains("reply digest")
        ));
        for malformed in [JsonValue::Null, JsonValue::U64(1)] {
            result
                .as_object_mut()
                .unwrap()
                .insert("sha256".into(), malformed);
            assert!(matches!(
                verify(&result),
                Err(error) if error.contains("reply digest")
            ));
        }

        result.as_object_mut().unwrap().remove("sha256");
        assert_eq!(verify(&result).unwrap(), PNG);
    }

    #[test]
    fn resize_and_screenshot_accept_their_existing_router_shapes() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("screenshot.png", fixture.0.pid);
        let fields = result.as_object_mut().unwrap();
        fields.remove("app_id");
        fields.remove("pid");
        fields.remove("sha256");
        let (png, digest) = verified_frame_png(&fixture.0, &result, [1, 1], None).unwrap();
        assert_eq!(png, PNG);
        assert_eq!(digest, DIGEST);

        let mut result = fixture.capture("resize.png", fixture.0.pid);
        add_resize_status(&mut result, &fixture.0, [1.0, 1.0], 1.0);
        let geometry = ResizeGeometry {
            requested: [1, 1],
            layout: [1.0, 1.0],
            dpi: 1.0,
        };
        let Ok(Reply::Frame(frame, _)) = Peer::load_resize(&fixture.0, &result, geometry.requested)
        else {
            panic!("valid resize receipt did not produce a frame");
        };
        assert!(frame.resize == Some(geometry));
    }

    #[test]
    fn resize_requires_requested_layout_with_dpi_rounding() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("resize.png", fixture.0.pid);
        // A one-pixel capture at DPI 1.25 spans 0.8 logical points.
        add_resize_status(&mut result, &fixture.0, [0.8, 0.8], 1.25);

        let accepted = Peer::load_resize(&fixture.0, &result, [1, 1]);
        let Ok(Reply::Frame(frame, _)) = accepted else {
            panic!("valid pixel rounding did not produce a frame");
        };
        assert!(
            frame.resize
                == Some(ResizeGeometry {
                    requested: [1, 1],
                    layout: [0.8, 0.8],
                    dpi: 1.25,
                })
        );
        assert_eq!(frame.pixels, [1, 1]);

        for requested in [[2, 1], [1, 2]] {
            assert!(
                matches!(
                    Peer::load_resize(&fixture.0, &result, requested),
                    Err(error) if error.contains("STALE_GEOMETRY")
                ),
                "resize accepted a frame for a different requested layout: {requested:?}"
            );
        }
    }

    #[test]
    fn resize_refuses_frame_with_contradictory_observed_window_geometry() {
        let fixture = Fixture::new();
        let mut result = fixture.capture("resize.png", fixture.0.pid);
        add_resize_status(&mut result, &fixture.0, [1.0, 1.0], 1.0);
        let verify = |result: &JsonValue| Peer::load_resize(&fixture.0, result, [1, 1]);

        for (field, inconsistent, reason) in [
            (
                "sz",
                JsonValue::Array(vec![2.0.into(), 1.0.into()]),
                "STALE_GEOMETRY",
            ),
            ("dpi", 2.0.into(), "STALE_GEOMETRY"),
            (
                "px",
                JsonValue::Array(vec![2_u64.into(), 1_u64.into()]),
                "STALE_GEOMETRY",
            ),
            ("i", (fixture.0.window + 1).into(), "WINDOW_UNVERIFIED"),
        ] {
            let mut mismatch = result.clone();
            let fields = mismatch.as_object_mut().unwrap();
            let rows = fields
                .get_mut("status")
                .unwrap()
                .as_object_mut()
                .unwrap()
                .get_mut("w")
                .unwrap()
                .as_array_mut()
                .unwrap();
            rows[0]
                .as_object_mut()
                .unwrap()
                .insert(field.into(), inconsistent);
            assert!(matches!(verify(&mismatch), Err(error) if error.contains(reason)));
        }
        result.as_object_mut().unwrap().remove("status");
        assert!(matches!(verify(&result), Err(error) if error.contains("STALE_GEOMETRY")));
    }

    #[cfg(windows)]
    #[test]
    fn frame_artifact_requires_the_exact_opened_file_path() {
        let fixture = Fixture::new();
        let directory = &fixture.0.artifacts;
        fixture.capture("preview.png", fixture.0.pid);
        for extension in ["png", "json"] {
            let expected = directory.join("preview").with_extension(extension);
            let sibling = directory.join("sibling").with_extension(extension);
            fs::copy(&expected, &sibling).unwrap();
            let bytes = fs::read(&expected).unwrap();
            let limit = bytes.len() as u64;
            let mismatch = open_frame_artifact_with_open(directory, &expected, limit, |_| {
                open_artifact(&sibling)
            });
            assert!(
                matches!(mismatch, Err(ref error) if error.contains("opened frame path")),
                "accepted a different {extension} file with the same bytes: {mismatch:?}"
            );
            let file = open_frame_artifact(directory, &expected, limit).unwrap();
            assert_eq!(read_frame_artifact(file, limit).unwrap(), bytes);
        }
    }

    #[test]
    fn frame_rejects_another_directory_a_wrong_window_and_a_mismatched_response_hash() {
        let fixture = Fixture::new();
        let other = Fixture::new();
        let foreign = other.capture("preview.png", other.0.pid);
        assert!(Peer::load_frame(&fixture.0, &foreign, None, None).is_err());

        let mut wrong_window = fixture.capture("window.png", fixture.0.pid);
        wrong_window
            .as_object_mut()
            .unwrap()
            .insert("w".into(), (fixture.0.window + 1).into());
        assert!(Peer::load_frame(&fixture.0, &wrong_window, None, None).is_err());

        let mut wrong_hash = fixture.capture("hash.png", fixture.0.pid);
        wrong_hash
            .as_object_mut()
            .unwrap()
            .insert("sha256".into(), "0".repeat(64).into());
        assert!(Peer::load_frame(&fixture.0, &wrong_hash, None, None).is_err());
    }

    #[test]
    fn preview_still_displays_verified_pixels_and_reuses_verified_unchanged_frames() {
        let fixture = Fixture::new();
        let result = fixture.capture("preview.png", fixture.0.pid);
        let Ok(Some((frame, image))) = Peer::load_frame(&fixture.0, &result, None, None) else {
            panic!("valid capture did not produce a frame");
        };
        assert_eq!(frame.sha256, DIGEST);
        assert_eq!(frame.pixels, [1, 1]);
        assert_eq!((image.width, image.height), (1, 1));
        assert!(matches!(
            Peer::load_frame(&fixture.0, &result, None, Some(DIGEST)),
            Ok(None)
        ));
    }
}
