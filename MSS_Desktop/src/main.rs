//! Native viewer for independently owned hidden MSS instances.
pub use makepad_widgets;
use makepad_widgets::makepad_draw::image_cache::ImageBuffer;
use makepad_widgets::*;

mod artifact_path;
mod codex_handoff;
mod explorer_dialog;
mod human_input;
mod recording;
mod remote_client;
mod runtime_paths;
use explorer_dialog::{ExplorerDialog, ExplorerOutcome};
use human_input::{Input, InputView, Press, committed_text, guest_point, key_code, mouse_button};
use recording::{ExportOptions, HandoffPackage};
use remote_client::{
    Completion, Frame, FrameSequence, InputGeometry, Job, PendingOwnedLaunch, RecordingCommand,
    RecordingStatus, Reply, ResizeGeometry, Session, Worker, WorkerSubmitError, is_outcome_unknown,
};
use std::collections::VecDeque;
use std::time::{Duration, Instant};

app_main!(App);

const TAB_NAMES: [&str; 4] = ["RudraOffice A", "RudraOffice B", "AI CAD", "Shared app"];
const AI_CAD_TAB: usize = 2;
const OTHER_APP_TAB: usize = 3;
const MAX_PENDING_INPUTS: usize = 24;
const LIVE_PREVIEW_INTERVAL: Duration = Duration::from_millis(250);
const DESKTOP_CLOSE_TIMEOUT: Duration = Duration::from_secs(95);
const DESKTOP_PENDING_TIMEOUT: f64 = 100.0;

script_mod! {
    use mod.prelude.widgets.*

    startup() do #(App::script_component(vm)) {
        ui: Root {
            main_window := Window {
                window.inner_size: vec2(1100, 720)
                body +: {
                    View {
                        width: Fill height: Fill flow: Down
                        show_bg: true draw_bg.color: #151b27
                        View {
                            width: Fill height: 52 flow: Right padding: 12 spacing: 14
                            align: Align{y: 0.5}
                            show_bg: true draw_bg.color: #202b3c
                            Label { text: "Makepad SandStudio" draw_text.text_style.font_size: 20 }
                        }
                        SplitPane {
                            width: Fill height: Fill
                            axis: Horizontal
                            align: SplitterAlign.FromA(235.0)
                            min_horizontal: 165.0 max_horizontal: 240.0
                            a: View {
                                width: Fill height: Fill flow: Down padding: 14 spacing: 10
                                show_bg: true draw_bg.color: #202736
                                first_tab := Button { text: "RudraOffice A" }
                                second_tab := Button { text: "RudraOffice B" }
                                cad_tab := Button { text: "AI CAD" }
                                shared_tab := Button { text: "Shared app" }
                                discover_app := Button { text: "Find shared apps" }
                                app_id_input := TextInput { width: Fill empty_text: "MSS App ID" }
                                attach_app := Button { text: "Attach App ID" }
                                detach_view := Button { text: "Detach view" }
                                launch_app := Button { text: "Launch selected app" }
                                close_tab := Button { text: "Close selected app" }
                            }
                            b: View {
                                width: Fill height: Fill flow: Down
                                viewer_status := Label { width: Fill text: "Select a tab and connect an app." }
                                viewer_app_id := Label { width: Fill text: "" }
                                shared_apps := Label { width: Fill text: "" }
                                View {
                                    width: Fill height: Fit flow: Right spacing: 8 padding: 4
                                    screenshot_action := Button { text: "Screenshot" }
                                    record_action := Button { text: "Start recording" }
                                    transfer_action := Button { text: "Prepare for Codex" }
                                    review_recording := Button { text: "Review files" }
                                }
                                recording_description := TextInput { width: Fill empty_text: "What did you demonstrate and what should happen?" }
                                View {
                                    width: Fill height: Fit flow: Right spacing: 10 padding: 4
                                    include_text := CheckBox { text: "Include typed text" }
                                    include_frames := CheckBox { text: "Include screenshots" }
                                    include_tree := CheckBox { text: "Include UI trees and their text" }
                                }
                                recording_status := Label { width: Fill text: "Review the files before sharing a package." }
                                View {
                                    width: Fill height: Fit flow: Right spacing: 8 padding: 4
                                    save_document := Button { text: "Save document" }
                                    browse_files := Button { text: "Browse saved files" }
                                    explorer_status := Label { width: Fill text: "" }
                                }
                                viewport := View {
                                    width: Fill height: Fill
                                    show_bg: true draw_bg.color: #293346
                                    preview := Image {
                                        width: Fill height: Fill fit: ImageFit.Smallest
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

#[derive(Default)]
struct Tab {
    session: Option<Session>,
    frame: Option<Frame>,
    frame_revision: u64,
    preview_observed_at: Option<Instant>,
    texture: Option<Texture>,
    error: Option<String>,
    input_error: Option<String>,
    input_geometry_stale: bool,
    unresolved_outcome: Option<String>,
    preview_recovery: Option<PreviewRecovery>,
    resize_storage_refusal: Option<([u32; 2], &'static str)>,
    recovered_frame_without_geometry: bool,
    resync: bool,
    launch_requested: bool,
    close_requested: bool,
    owner_close_recovery: Option<OwnerCloseRecovery>,
    pending_owned_launch: Option<PendingOwnedLaunch>,
    detach_requested: bool,
    attach_requested: Option<String>,
    pending_attachment_cleanup: Option<String>,
    discover_requested: bool,
    discovered: Vec<(String, u64)>,
    hidden: bool,
    recording: Option<RecordingStatus>,
    recording_issue: Option<RecordingIssue>,
    record_request: Option<RecordingCommand>,
    record_busy: bool,
    recording_description: String,
    prepared_handoff: Option<HandoffPackage>,
    handoff: Option<codex_handoff::Pending>,
    handoff_result: Option<codex_handoff::Delivery>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum OwnerCloseRecovery {
    AwaitingCheck,
    CheckRequested,
    Checking,
    Unverified,
}

enum RecordingIssue {
    Error(String),
    Unverified { request_not_dispatched: bool },
}

impl RecordingIssue {
    fn message(&self) -> &str {
        match self {
            Self::Error(message) => message,
            Self::Unverified {
                request_not_dispatched: false,
            } => "MSS · OUTCOME_UNKNOWN · Recording completion unverified",
            Self::Unverified {
                request_not_dispatched: true,
            } => {
                "MSS · OUTCOME_UNKNOWN · Recording completion unverified · NOT_DISPATCHED · Latest recording request was not sent"
            }
        }
    }
}

enum PreviewRecovery {
    CaptureUnavailable {
        previous_resize: Option<(ResizeGeometry, [u32; 2])>,
        requested: bool,
    },
    UnmappedCapture(Session),
    MappingChanged {
        session: Session,
        obsolete_size: [u32; 2],
    },
    ResizeReadback {
        session: Session,
        requested: bool,
    },
}

impl Tab {
    fn can_connect(&self) -> bool {
        self.session.is_none()
            && self.pending_attachment_cleanup.is_none()
            && self.pending_owned_launch.is_none()
            && self.owner_close_recovery.is_none()
    }

    fn holds_app(&self, id: &str) -> bool {
        self.session
            .as_ref()
            .is_some_and(|session| session.id == id)
            || self.pending_attachment_cleanup.as_deref() == Some(id)
            || self
                .pending_owned_launch
                .as_ref()
                .is_some_and(|launch| launch.id == id)
    }

    fn reserve_owned_launch(&mut self, launch: PendingOwnedLaunch) {
        self.launch_requested = false;
        self.attach_requested = None;
        self.detach_requested = false;
        self.pending_owned_launch = Some(launch);
    }

    fn remember_pending_owned_launch(&mut self, launch: PendingOwnedLaunch) {
        self.reserve_owned_launch(launch);
        self.remember_unconfirmed_close(
            "MSS · CLEANUP_PENDING · Launch failed; select Check cleanup".into(),
            None,
        );
    }

    fn can_finish_attachment_cleanup(&self) -> bool {
        self.pending_attachment_cleanup.as_ref().is_some_and(|id| {
            self.session
                .as_ref()
                .is_none_or(|session| !session.owner && &session.id == id)
        }) && self.unresolved_outcome.is_none()
    }

    fn request_detach(&mut self, in_flight: bool) {
        self.detach_requested = if self.pending_attachment_cleanup.is_some() {
            !in_flight && self.can_finish_attachment_cleanup()
        } else {
            self.session.as_ref().is_some_and(|session| !session.owner)
                || (self.session.is_none() && in_flight)
        };
    }

    fn remember_attachment_cleanup(
        &mut self,
        id: String,
        error: Option<String>,
        recording: Option<RecordingStatus>,
    ) {
        // A click made before the cleanup receipt is not a request to recover it.
        self.detach_requested = false;
        self.launch_requested = false;
        self.attach_requested = None;
        if self
            .session
            .as_ref()
            .is_some_and(|session| session.owner || session.id != id)
            || self
                .pending_attachment_cleanup
                .as_ref()
                .is_some_and(|current| current != &id)
        {
            self.set_session_error(
                "MSS · OUTCOME_UNKNOWN · Attachment cleanup identity changed".into(),
            );
            return;
        }
        self.pending_attachment_cleanup = Some(id);
        if let Some(status) = recording {
            self.recording = Some(status);
            self.recording_issue = None;
        }
        self.invalidate_recording();
        self.set_session_error(error.unwrap_or_else(|| {
            "MSS · CLEANUP_PENDING · Select Finish detach to release the attachment".into()
        }));
    }

    fn confirm_attachment_release(&mut self, id: &str) {
        if self.pending_attachment_cleanup.as_deref() == Some(id)
            && self
                .session
                .as_ref()
                .is_none_or(|session| !session.owner && session.id == id)
        {
            if self.session.is_some() {
                self.finish_disconnection(None, None);
            } else {
                self.pending_attachment_cleanup = None;
                self.detach_requested = false;
                self.error = None;
            }
        } else {
            self.set_session_error(
                "MSS · OUTCOME_UNKNOWN · Attachment release did not match this tab".into(),
            );
        }
    }

    fn request_close(&mut self) -> bool {
        if self.owner_close_recovery.is_some()
            || !self.session.as_ref().is_some_and(|session| session.owner)
        {
            return false;
        }
        self.close_requested = true;
        true
    }

    fn request_owner_close_check(&mut self, in_flight: bool) -> bool {
        if in_flight
            || self.owner_close_recovery != Some(OwnerCloseRecovery::AwaitingCheck)
            || (self.pending_owned_launch.is_none()
                && !self.session.as_ref().is_some_and(|session| session.owner))
        {
            return false;
        }
        self.owner_close_recovery = Some(OwnerCloseRecovery::CheckRequested);
        true
    }

    fn finish_disconnection(&mut self, recording: Option<RecordingStatus>, error: Option<String>) {
        if let Some(status) = recording {
            self.recording = Some(status);
            self.recording_issue = None;
        }
        self.invalidate_recording();
        *self = Self {
            recording: self.recording.take(),
            recording_issue: self.recording_issue.take(),
            recording_description: std::mem::take(&mut self.recording_description),
            handoff: self.handoff.take(),
            handoff_result: self.handoff_result.take(),
            prepared_handoff: self.prepared_handoff.take(),
            unresolved_outcome: self.unresolved_outcome.take(),
            error,
            ..Self::default()
        };
    }

    fn remember_unconfirmed_close(&mut self, error: String, recording: Option<RecordingStatus>) {
        self.close_requested = false;
        self.owner_close_recovery = Some(OwnerCloseRecovery::AwaitingCheck);
        self.set_session_display_error(error);
        if recording.is_some() {
            self.recording = recording;
        }
    }

    fn mark_owner_close_unverified(&mut self, error: String) {
        self.owner_close_recovery = Some(OwnerCloseRecovery::Unverified);
        self.set_session_display_error(error);
    }

    fn take_lifecycle_job(&mut self) -> Option<Job> {
        let close = std::mem::take(&mut self.close_requested);
        let detach = std::mem::take(&mut self.detach_requested);
        if self.owner_close_recovery == Some(OwnerCloseRecovery::CheckRequested)
            && let Some(launch) = &self.pending_owned_launch
        {
            self.owner_close_recovery = Some(OwnerCloseRecovery::Checking);
            return Some(Job::RecheckOwnedLaunch(launch.clone()));
        }
        match &self.session {
            Some(session)
                if session.owner
                    && self.owner_close_recovery == Some(OwnerCloseRecovery::CheckRequested) =>
            {
                self.owner_close_recovery = Some(OwnerCloseRecovery::Checking);
                Some(Job::RecheckOwnedClose(session.clone()))
            }
            Some(session) if close && session.owner && self.owner_close_recovery.is_none() => {
                Some(Job::Close(session.clone()))
            }
            Some(session)
                if detach && !session.owner && self.pending_attachment_cleanup.is_none() =>
            {
                Some(Job::Detach(session.clone()))
            }
            _ if detach && self.can_finish_attachment_cleanup() => self
                .pending_attachment_cleanup
                .clone()
                .map(Job::RecoverAttachment),
            _ => None,
        }
    }

    fn recording_active(&self) -> bool {
        !self.recording_unverified() && self.recording.as_ref().is_some_and(|status| status.active)
    }

    fn recording_unverified(&self) -> bool {
        matches!(
            self.recording_issue,
            Some(RecordingIssue::Unverified { .. })
        )
    }

    fn invalidate_recording(&mut self) {
        let queued = self.record_request.take().is_some();
        let busy = std::mem::take(&mut self.record_busy);
        if (busy && !queued) || self.recording_active() {
            self.recording_issue = Some(RecordingIssue::Unverified {
                request_not_dispatched: queued,
            });
        } else if queued && !self.recording_unverified() {
            self.recording_issue = Some(RecordingIssue::Error(
                "MSS · NOT_DISPATCHED · Recording request was still queued".into(),
            ));
        }
    }

    fn request_recording(&mut self, command: RecordingCommand) {
        self.record_busy = true;
        self.record_request = Some(command);
    }

    fn accept_recording_status(&mut self, status: RecordingStatus) -> bool {
        let previous = self
            .recording
            .as_ref()
            .and_then(|status| status.recording_directory.as_ref());
        let started = status.active
            && status.recording_directory.is_some()
            && status.recording_directory.as_ref() != previous;
        if started {
            self.prepared_handoff = None;
            if self.handoff.is_none() {
                self.handoff_result = None;
            }
        }
        self.recording = Some(status);
        started
    }

    fn recording_failed(&mut self, message: String) {
        self.record_busy = false;
        if !self.recording_unverified() {
            self.recording_issue = Some(RecordingIssue::Error(message));
        }
    }

    fn submit_job(
        &mut self,
        worker: &Worker,
        slot: usize,
        job: Job,
    ) -> Result<(), WorkerSubmitError> {
        let recording = matches!(job, Job::Recording { .. });
        let explorer_job = job.is_explorer();
        let recheck = job.is_owner_cleanup_recheck();
        let Err(rejection) = worker.send(slot, job) else {
            if recording {
                self.recording_issue = None;
            }
            return Ok(());
        };
        if recording {
            if rejection == WorkerSubmitError::Closed && self.recording_active() {
                self.record_busy = false;
                self.recording_issue = Some(RecordingIssue::Unverified {
                    request_not_dispatched: true,
                });
            } else {
                self.recording_failed(
                    "MSS · NOT_DISPATCHED · Worker did not accept the recording request".into(),
                );
            }
        } else if recheck && rejection == WorkerSubmitError::Busy {
            self.owner_close_recovery = Some(OwnerCloseRecovery::AwaitingCheck);
            self.set_session_display_error(
                "MSS · NOT_DISPATCHED · Cleanup check was not queued".into(),
            );
        } else if recheck {
            self.mark_owner_close_unverified(
                "MSS · NOT_DISPATCHED · Original connection is unavailable".into(),
            );
        } else if !explorer_job {
            let error = match rejection {
                WorkerSubmitError::Closed => "MSS · TRANSPORT_LOST · Desktop worker stopped",
                WorkerSubmitError::Busy => "MSS · NOT_DISPATCHED · Worker queue is busy",
            };
            self.set_session_error(error.into());
        }
        Err(rejection)
    }

    fn has_unresolved_outcome(&self) -> bool {
        self.unresolved_outcome.is_some()
            || self.input_error.as_deref().is_some_and(is_outcome_unknown)
    }

    fn automatic_resize_allowed(&self, size: [u32; 2]) -> bool {
        self.session
            .as_ref()
            .is_some_and(|session| session.resize_allowed)
            && !self.has_unresolved_outcome()
            && self
                .resize_storage_refusal
                .is_none_or(|(requested, _)| requested != size)
    }

    fn remember_unresolved_outcome(&mut self, error: &str) {
        if self.unresolved_outcome.is_none() && is_outcome_unknown(error) {
            self.unresolved_outcome = Some(error.into());
        }
    }

    fn set_session_error(&mut self, error: String) {
        self.remember_unresolved_outcome(&error);
        self.set_session_display_error(error);
    }

    fn set_session_display_error(&mut self, error: String) {
        self.frame = None;
        self.texture = None;
        self.preview_recovery = None;
        self.error = Some(error);
    }

    fn complete_resize_storage_refusal(
        &mut self,
        session: &Session,
        requested: [u32; 2],
        code: &'static str,
    ) -> bool {
        if self.session.as_ref() != Some(session) {
            return false;
        }
        self.frame = None;
        self.texture = None;
        self.preview_recovery = None;
        self.resize_storage_refusal = Some((requested, code));
        true
    }

    fn complete_preview_mapping_change(
        &mut self,
        session: &Session,
        requested: [u32; 2],
        viewport: Option<[u32; 2]>,
    ) -> bool {
        if self.session.as_ref() != Some(session) {
            return false;
        }
        self.frame = None;
        self.texture = None;
        if self.error.is_none() && viewport.is_none_or(|size| size == requested) {
            self.set_session_error(remote_client::STALE_PREVIEW_MAPPING.into());
            self.preview_recovery = Some(PreviewRecovery::MappingChanged {
                session: session.clone(),
                obsolete_size: requested,
            });
        }
        true
    }

    fn set_input_error(&mut self, error: Option<String>) {
        if let Some(error) = &error {
            self.remember_unresolved_outcome(error);
        }
        self.input_error = error;
    }

    fn complete_input(
        &mut self,
        result: Result<(), String>,
        recording: Option<RecordingStatus>,
    ) -> bool {
        self.set_input_error(result.err());
        if recording.is_some() {
            self.recording = recording;
        }
        self.input_error.is_some()
    }

    fn describe_unresolved_outcome(&self, text: String, current: Option<&str>) -> String {
        match self.unresolved_outcome.as_deref() {
            Some(prior) if Some(prior) != current => format!("{text} · {prior}"),
            _ => text,
        }
    }

    fn error_status(&self, fallback: String) -> String {
        let current = self.error.as_deref();
        let status = self.error.clone().unwrap_or(fallback);
        self.describe_unresolved_outcome(status, current)
    }

    fn update_frame_sequence(&mut self, sequence: FrameSequence) -> bool {
        let Some(frame) = self.frame.as_mut() else {
            return false;
        };
        if frame.sequence == sequence {
            return false;
        }
        frame.sequence = sequence;
        self.frame_revision = self.frame_revision.wrapping_add(1);
        self.clear_stale_frame_notice(sequence);
        true
    }

    fn clear_stale_frame_notice(&mut self, sequence: FrameSequence) {
        if matches!(sequence, FrameSequence::Observed(_))
            && self.input_error.as_deref() == Some(remote_client::STALE_INPUT_FRAME)
        {
            self.input_error = None;
        }
    }

    fn replace_frame(&mut self, frame: Frame) {
        self.clear_stale_frame_notice(frame.sequence);
        if frame.resize.is_some() {
            self.resize_storage_refusal = None;
            self.input_geometry_stale = false;
            if self.input_error.as_deref() == Some(remote_client::STALE_INPUT_GEOMETRY) {
                self.input_error = None;
            }
        }
        self.recovered_frame_without_geometry = frame.resize.is_none()
            && matches!(
                self.preview_recovery,
                Some(PreviewRecovery::UnmappedCapture(_))
            );
        self.frame_revision = self.frame_revision.wrapping_add(1);
        self.frame = Some(frame);
    }

    fn install_frame(&mut self, cx: &mut Cx, frame: Frame, image: ImageBuffer) {
        let existing = self
            .texture
            .as_ref()
            .filter(|texture| texture.texture_id() != cx.null_texture().texture_id());
        // A verified repeat can supply new geometry without changing the displayed pixels.
        let reuse = image.animation.is_none()
            && self.frame.as_ref().is_some_and(|previous| {
                previous.sha256 == frame.sha256 && previous.pixels == frame.pixels
            })
            && existing.is_some_and(|texture| {
                matches!(texture.get_format(cx),
                TextureFormat::VecBGRAu8_32 { width, height, .. }
                | TextureFormat::VecMipBGRAu8_32 { width, height, .. }
                    if (*width, *height) == (image.width, image.height))
            });
        if !reuse {
            // Keep the handle for changed pixels only when the upload can stay partial.
            if image.animation.is_none()
                && let Some(texture) = existing
                && matches!(texture.get_format(cx),
                    TextureFormat::VecBGRAu8_32 {
                        width, height, updated: TextureUpdated::Empty | TextureUpdated::Partial(_), ..
                    } if (*width, *height) == (image.width, image.height))
            {
                let area = RectUsize::new(
                    PointUsize::new(0, 0),
                    SizeUsize::new(image.width, image.height),
                );
                texture.put_back_vec_u32(cx, image.data, Some(area));
            } else {
                self.texture = Some(image.into_new_texture(cx));
            }
        }
        self.replace_frame(frame);
        self.preview_observed_at = Some(Instant::now());
    }

    fn downgrade_preview(&mut self, resize_allowed: bool) {
        if let Some(session) = self.session.as_mut() {
            session.resize_allowed = resize_allowed;
            session.input_allowed = false;
        }
        if !resize_allowed {
            if let Some(frame) = self.frame.as_mut() {
                frame.resize = None;
            }
            self.resync = false;
        }
        self.input_error = None;
    }

    fn begin_resize_readback_recovery(
        &mut self,
        session: Session,
        error: String,
        recording: Option<RecordingStatus>,
    ) -> bool {
        if self.session.as_ref() != Some(&session) {
            return false;
        }
        self.remember_unresolved_outcome(&error);
        self.set_session_display_error("MSS · Select this tab to read a new frame".into());
        self.preview_recovery = Some(PreviewRecovery::ResizeReadback {
            session,
            requested: false,
        });
        if recording.is_some() {
            self.recording = recording;
        }
        true
    }

    fn accepts_recovery_frame(&self) -> bool {
        if let Some(
            PreviewRecovery::ResizeReadback { session, .. }
            | PreviewRecovery::UnmappedCapture(session),
        ) = &self.preview_recovery
        {
            self.session.as_ref() == Some(session)
                && !self.hidden
                && !self.close_requested
                && !self.detach_requested
                && self.owner_close_recovery.is_none()
        } else {
            true
        }
    }

    fn request_preview_recovery(&mut self) {
        if let Some(
            PreviewRecovery::CaptureUnavailable { requested, .. }
            | PreviewRecovery::ResizeReadback { requested, .. },
        ) = self.preview_recovery.as_mut()
        {
            *requested = true;
        }
    }
}

struct DrawnInput {
    view: InputView,
    area: Area,
    rect: Rect,
    clip: Rect,
}

impl DrawnInput {
    fn matches(&self, view: &InputView, rect: Rect, clip: Rect) -> bool {
        &self.view == view && self.rect == rect && self.clip == clip
    }
}

#[derive(Default)]
struct ExplorerView {
    queued: Option<(usize, Job)>,
    dialog: Option<(usize, ExplorerDialog)>,
    waiting: bool,
    timer: Timer,
}

#[derive(Script, ScriptHook)]
pub struct App {
    #[live]
    ui: WidgetRef,
    #[rust]
    worker: Option<Worker>,
    #[rust]
    tabs: [Tab; TAB_NAMES.len()],
    #[rust]
    selected: usize,
    #[rust]
    pending: Option<usize>,
    #[rust]
    pending_timer: Timer,
    #[rust]
    close_deadline: Option<Instant>,
    #[rust]
    viewport: Option<[u32; 2]>,
    #[rust]
    debounce: Timer,
    #[rust]
    displayed: Option<(usize, String)>,
    #[rust]
    drawn_input: Option<DrawnInput>,
    #[rust]
    press: Option<Press>,
    #[rust]
    human_inputs: VecDeque<(InputView, Input)>,
    #[rust]
    last_recorded_move: Option<Instant>,
    #[rust]
    explorer: ExplorerView,
}

fn report_unconfirmed_handoff_close(name: &str, delivery: &codex_handoff::Delivery) {
    remote_client::report_shutdown_error(format_args!(
        "MSS · {} · Codex handoff ({name}) · {}",
        delivery.status, delivery.message
    ));
}

fn desktop_close_timeout_message(tabs: &[Tab]) -> String {
    let mut message = String::from("MSS · CLEANUP_PENDING · Desktop worker exit was not confirmed");
    for (tab, name) in tabs.iter().zip(TAB_NAMES) {
        if !tab.recording_unverified() {
            continue;
        }
        // Invalidation preserves the last receipt while hiding its live status.
        let code = if tab.recording.as_ref().is_some_and(|status| status.active) {
            "RECORDING_FINALIZATION_UNVERIFIED"
        } else {
            "RECORDING_COMPLETION_UNVERIFIED"
        };
        message.push_str(&format!(" · {code} ({name})"));
    }
    message
}

fn invalidate_worker_tabs(tabs: &mut [Tab], affected_slot: Option<usize>, failure: &str) {
    for (slot, tab) in tabs.iter_mut().enumerate() {
        tab.resize_storage_refusal = None;
        tab.close_requested = false;
        tab.detach_requested = false;
        tab.attach_requested = None;
        tab.launch_requested = false;
        tab.invalidate_recording();
        tab.discover_requested = false;
        if tab.session.is_some()
            || tab.pending_attachment_cleanup.is_some()
            || tab.owner_close_recovery.is_some()
            || affected_slot == Some(slot)
            || tab.unresolved_outcome.is_some()
        {
            let error = if affected_slot != Some(slot) && is_outcome_unknown(failure) {
                "MSS · TRANSPORT_LOST · Desktop worker unavailable"
            } else {
                failure
            };
            if tab.owner_close_recovery.is_some() {
                tab.mark_owner_close_unverified(error.into());
            } else {
                tab.set_session_error(error.into());
            }
        }
    }
}

fn lifecycle_requested(tabs: &[Tab]) -> Option<usize> {
    tabs.iter().position(|tab| {
        tab.close_requested
            || tab.detach_requested
            || tab.owner_close_recovery == Some(OwnerCloseRecovery::CheckRequested)
    })
}

fn take_next_lifecycle_job(tabs: &mut [Tab]) -> Option<(usize, Job)> {
    tabs.iter_mut()
        .enumerate()
        .find_map(|(slot, tab)| tab.take_lifecycle_job().map(|job| (slot, job)))
}

fn take_attach_request(tabs: &mut [Tab], slot: usize) -> Option<String> {
    let id = tabs[slot].attach_requested.take()?;
    if !tabs[slot].can_connect() || tabs.iter().any(|tab| tab.holds_app(&id)) {
        tabs[slot].set_session_error(
            "MSS · NOT_DISPATCHED · An attachment is already active or awaiting cleanup".into(),
        );
        return None;
    }
    Some(id)
}

fn refresh_job(tab: &mut Tab, size: [u32; 2]) -> Option<Job> {
    let session = tab.session.as_ref()?;
    if tab.hidden
        || tab.close_requested
        || tab.detach_requested
        || tab.owner_close_recovery.is_some()
    {
        return None;
    }
    if tab.error.is_some() {
        match tab.preview_recovery.as_mut()? {
            PreviewRecovery::CaptureUnavailable {
                previous_resize,
                requested,
            } => {
                if !std::mem::take(requested) {
                    return None;
                }
                let previous_resize =
                    previous_resize.filter(|(geometry, _)| geometry.requested == size);
                let session = session.clone();
                if previous_resize.is_none() {
                    tab.preview_recovery = Some(PreviewRecovery::UnmappedCapture(session.clone()));
                }
                return Some(Job::Preview {
                    session,
                    previous_sha256: None,
                    previous_resize,
                });
            }
            PreviewRecovery::UnmappedCapture(_) => return None,
            PreviewRecovery::ResizeReadback {
                session: observed,
                requested,
            } => {
                if !std::mem::take(requested) || observed != session {
                    return None;
                }
                return Some(Job::Preview {
                    session: session.clone(),
                    previous_sha256: None,
                    previous_resize: None,
                });
            }
            PreviewRecovery::MappingChanged {
                session: observed,
                obsolete_size,
            } => {
                if observed != session
                    || *obsolete_size == size
                    || tab.error.as_deref() != Some(remote_client::STALE_PREVIEW_MAPPING)
                {
                    return None;
                }
                tab.preview_recovery = None;
                tab.error = None;
            }
        }
    }
    let previous_resize = tab
        .frame
        .as_ref()
        .and_then(|frame| frame.resize.map(|geometry| (geometry, frame.pixels)));
    if tab.input_geometry_stale
        && previous_resize.is_some_and(|(geometry, _)| geometry.requested == size)
    {
        // Require a verified mapping even when the new frame has the same digest.
        return Some(Job::Preview {
            session: session.clone(),
            previous_sha256: None,
            previous_resize,
        });
    }
    let outcome_unresolved = tab.has_unresolved_outcome();
    if tab.automatic_resize_allowed(size)
        && (tab.resync || previous_resize.is_none_or(|(geometry, _)| geometry.requested != size))
    {
        return Some(Job::Resize {
            session: session.clone(),
            size,
        });
    }
    // An observer-only refresh can replace an obsolete mapping even if the digest repeats.
    let mapping_obsolete = previous_resize.is_some_and(|(geometry, _)| geometry.requested != size);
    let (previous_sha256, previous_resize) = if outcome_unresolved && mapping_obsolete {
        (None, None)
    } else {
        (
            tab.frame.as_ref().map(|frame| frame.sha256.clone()),
            previous_resize,
        )
    };
    Some(Job::Preview {
        session: session.clone(),
        previous_sha256,
        previous_resize,
    })
}

fn stable_preview_wait(observed: Instant, now: Instant) -> Duration {
    LIVE_PREVIEW_INTERVAL
        .saturating_sub(now.saturating_duration_since(observed))
        .max(Duration::from_millis(1))
}

fn due_preview_before_input(
    tab: &mut Tab,
    selected: usize,
    size: [u32; 2],
    inputs: &VecDeque<(InputView, Input)>,
    now: Instant,
) -> Option<Job> {
    let (view, input) = inputs.front()?;
    let session = tab.session.as_ref()?;
    let frame = tab.frame.as_ref()?;
    let resize = frame.resize?;
    if view.slot != selected
        || view.app_id != session.id
        || view.pid != session.pid
        || tab.error.is_some()
        || tab.preview_recovery.is_some()
        || tab.resync
        || now.saturating_duration_since(tab.preview_observed_at?) < LIVE_PREVIEW_INTERVAL
        || resize.requested != size
    {
        return None;
    }
    let can_yield = match input {
        Input::Move { .. } => {
            inputs.len() == 1 && view.frame_revision == tab.frame_revision && tab.recording_active()
        }
        Input::Key { .. } | Input::Text(_) => {
            session.input_allowed
                && !tab.has_unresolved_outcome()
                && view.geometry.resize == resize
                && view.geometry.pixels == frame.pixels
        }
        _ => false,
    };
    if !can_yield {
        return None;
    }
    refresh_job(tab, size).filter(|job| matches!(job, Job::Preview { .. }))
}

impl App {
    fn displayed_input_view(&self) -> Option<InputView> {
        let tab = &self.tabs[self.selected];
        let session = tab.session.as_ref()?;
        let frame = tab.frame.as_ref()?;
        let resize = frame.resize?;
        if !session.input_allowed
            || tab.input_geometry_stale
            || tab.has_unresolved_outcome()
            || tab.hidden
            || tab.close_requested
            || tab.detach_requested
            || tab.error.is_some()
            || Some(resize.requested) != self.viewport
            || !self
                .displayed
                .as_ref()
                .is_some_and(|(slot, hash)| *slot == self.selected && *hash == frame.sha256)
        {
            return None;
        }
        Some(InputView {
            slot: self.selected,
            app_id: session.id.clone(),
            pid: session.pid,
            frame_revision: tab.frame_revision,
            frame_sequence: frame.sequence,
            geometry: InputGeometry {
                resize,
                pixels: frame.pixels,
            },
        })
    }

    fn current_drawn_input(&self, cx: &Cx) -> Option<&DrawnInput> {
        let drawn = self.drawn_input.as_ref()?;
        let view = self.displayed_input_view()?;
        if !view.frame_sequence.allows_pointer()
            || drawn.area != self.ui.image(cx, ids!(preview)).area()
            || !drawn.area.is_valid(cx)
            || !drawn.matches(&view, drawn.area.rect(cx), drawn.area.clipped_rect(cx))
        {
            return None;
        }
        Some(drawn)
    }

    fn record_input_draw(&mut self, cx: &Cx, prior_area: Area, candidate: Option<InputView>) {
        let area = self.ui.image(cx, ids!(preview)).area();
        if area == prior_area && area.is_valid(cx) {
            // A draw for another widget does not certify a new preview.
            return;
        }
        let drawn = candidate
            .filter(|view| area.is_valid(cx) && self.displayed_input_view().as_ref() == Some(view))
            .map(|view| DrawnInput {
                view,
                area,
                rect: area.rect(cx),
                clip: area.clipped_rect(cx),
            });
        self.set_drawn_input(drawn);
    }

    fn set_drawn_input(&mut self, drawn: Option<DrawnInput>) {
        if !self
            .drawn_input
            .as_ref()
            .zip(drawn.as_ref())
            .is_some_and(|(previous, next)| previous.matches(&next.view, next.rect, next.clip))
        {
            self.press = None;
            self.human_inputs
                .retain(|(_, event)| !event.requires_drawn_coordinates());
        }
        self.drawn_input = drawn;
    }

    fn clear_pointer_input(&mut self, slot: usize) {
        if self
            .press
            .as_ref()
            .is_some_and(|press| press.view.slot == slot)
        {
            self.press = None;
        }
        self.human_inputs
            .retain(|(view, event)| view.slot != slot || !event.requires_drawn_coordinates());
    }

    fn clear_human_focus(&mut self, cx: &mut Cx) {
        self.press = None;
        self.human_inputs.clear();
        let area = self.ui.image(cx, ids!(preview)).area();
        if cx.key_focus() == area {
            cx.set_key_focus(Area::Empty);
        }
    }

    fn handle_human_input(&mut self, cx: &mut Cx, event: &Event) {
        if matches!(event, Event::WindowLostFocus(_))
            || matches!(event, Event::KeyFocus(focus)
                if focus.prev == self.ui.image(cx, ids!(preview)).area())
        {
            self.clear_human_focus(cx);
            return;
        }
        if !matches!(
            event,
            Event::MouseDown(_)
                | Event::MouseMove(_)
                | Event::MouseUp(_)
                | Event::FingerCancel(_)
                | Event::Scroll(_)
                | Event::KeyDown(_)
                | Event::TextInput(_)
        ) {
            return;
        }
        let drawn = if matches!(event, Event::KeyDown(_) | Event::TextInput(_)) {
            self.drawn_input.as_ref().filter(|drawn| {
                drawn.area.is_valid(cx)
                    && self
                        .displayed_input_view()
                        .is_some_and(|view| drawn.view.same_target(&view))
            })
        } else {
            self.current_drawn_input(cx)
        };
        let Some(drawn) = drawn else {
            if matches!(event, Event::MouseUp(_) | Event::FingerCancel(_)) {
                self.press = None;
            }
            return;
        };
        let (view, area, rect, clip) = (drawn.view.clone(), drawn.area, drawn.rect, drawn.clip);
        let point = |abs| guest_point(abs, rect, clip, view.geometry.resize.layout);
        if let Event::MouseDown(mouse) = event
            && point(mouse.abs).is_none()
        {
            self.clear_human_focus(cx);
            return;
        }
        if let Event::MouseMove(motion) = event {
            if self.tabs[self.selected].recording_active()
                && self.press.is_none()
                && self.human_inputs.is_empty()
                && self
                    .last_recorded_move
                    .is_none_or(|time| time.elapsed() >= Duration::from_millis(75))
                && !motion.modifiers.logo
                && let Some(point) = point(motion.abs)
            {
                self.last_recorded_move = Some(Instant::now());
                self.human_inputs.push_back((
                    view,
                    Input::Move {
                        point,
                        modifiers: motion.modifiers,
                    },
                ));
                self.drive_selected(cx);
            }
            return;
        }
        let input = match event.hits(cx, area) {
            Hit::FingerDown(down) => {
                if let (Some(point), Some(button)) =
                    (point(down.abs), down.mouse_button().and_then(mouse_button))
                    && !down.modifiers.logo
                {
                    self.press = Some(Press {
                        view,
                        point,
                        button,
                        modifiers: down.modifiers,
                    });
                }
                return;
            }
            Hit::FingerUp(up) => {
                let Some(press) = self.press.take() else {
                    return;
                };
                if up.cancelled
                    || !up.is_over
                    || press.view != view
                    || up.mouse_button().and_then(mouse_button) != Some(press.button)
                {
                    return;
                }
                let Some(end) = point(up.abs) else {
                    return;
                };
                cx.set_key_focus(area);
                if (up.abs - up.abs_start).length() < 3.0 {
                    Input::Click {
                        point: end,
                        button: press.button,
                        modifiers: press.modifiers,
                    }
                } else {
                    Input::Drag {
                        start: press.point,
                        end,
                        button: press.button,
                        modifiers: press.modifiers,
                    }
                }
            }
            Hit::FingerScroll(scroll) if !scroll.modifiers.logo => {
                let Some(point) = point(scroll.abs) else {
                    return;
                };
                let delta = scroll.scroll;
                if !delta.x.is_finite()
                    || !delta.y.is_finite()
                    || !(0.0 < delta.x.abs().max(delta.y.abs())
                        && delta.x.abs().max(delta.y.abs()) <= 10000.0)
                {
                    return;
                }
                Input::Scroll {
                    point,
                    delta,
                    modifiers: scroll.modifiers,
                }
            }
            Hit::KeyDown(key) if self.press.is_none() => {
                if tab_profile(view.slot) == Some("rudraoffice")
                    && self.tabs[view.slot]
                        .session
                        .as_ref()
                        .is_some_and(|session| session.owner)
                    && key.key_code == KeyCode::KeyS
                    && key.modifiers.control
                    && !key.modifiers.shift
                    && !key.modifiers.alt
                    && !key.modifiers.logo
                {
                    if !key.is_repeat {
                        self.request_explorer(cx, true);
                    }
                    return;
                }
                let Some(code) = key_code(key) else {
                    return;
                };
                Input::Key {
                    code,
                    modifiers: key.modifiers,
                }
            }
            Hit::TextInput(text) if self.press.is_none() => {
                let Some(text) = committed_text(text) else {
                    return;
                };
                Input::Text(text)
            }

            _ => return,
        };
        if self.human_inputs.len() == MAX_PENDING_INPUTS {
            self.clear_human_focus(cx);
            self.tabs[self.selected].input_error =
                Some("Input queue full · click the preview to continue".into());
            self.show_selected(cx);
            return;
        }
        self.human_inputs.push_back((view, input));
        self.drive_selected(cx);
    }
    fn show_recording(&mut self, cx: &mut Cx) {
        let tab = &self.tabs[self.selected];
        let active = tab.recording_active();
        self.ui.button(cx, ids!(record_action)).set_text(
            cx,
            if tab.recording_unverified() {
                "Recording unavailable"
            } else if active {
                "Stop recording"
            } else {
                "Start recording"
            },
        );
        let label = if tab.handoff.is_some() {
            "Sending to Codex…"
        } else if tab.prepared_handoff.is_some() {
            "Send to Codex"
        } else {
            "Prepare for Codex"
        };
        self.ui
            .button(cx, ids!(transfer_action))
            .set_text(cx, label);
        let result_text;
        let text = if tab.handoff.is_some() {
            "SENDING · Codex is reading the reviewed package"
        } else if let Some(result) = &tab.handoff_result {
            result_text = if result.status == "RECEIVED" {
                format!(
                    "RECEIVED · {} · Review files for analysis",
                    result.directory.display()
                )
            } else {
                format!(
                    "{} · {} · {}",
                    result.status,
                    result.message,
                    result.directory.display()
                )
            };
            &result_text
        } else if tab.record_busy {
            "Saving recording data…"
        } else {
            tab.recording
                .as_ref()
                .map_or("Review the files before sharing a package.", |status| {
                    status.message.as_str()
                })
        };
        let label = self.ui.label(cx, ids!(recording_status));
        if let Some(issue) = &tab.recording_issue {
            if tab.handoff.is_some() || tab.handoff_result.is_some() {
                label.set_text(cx, &format!("{text} · {}", issue.message()));
            } else {
                label.set_text(cx, issue.message());
            }
        } else {
            label.set_text(cx, text);
        }
    }

    fn reset_export_options(&self, cx: &mut Cx) {
        self.ui
            .check_box(cx, ids!(include_text))
            .set_active(cx, false, Animate::No);
        self.ui
            .check_box(cx, ids!(include_frames))
            .set_active(cx, false, Animate::No);
        self.ui
            .check_box(cx, ids!(include_tree))
            .set_active(cx, false, Animate::No);
    }

    fn poll_handoffs(&mut self, cx: &mut Cx) {
        let mut redraw = false;
        for (slot, tab) in self.tabs.iter_mut().enumerate() {
            let Some(delivery) = tab.handoff.as_ref().and_then(codex_handoff::Pending::poll) else {
                continue;
            };
            if self.close_deadline.is_some() && delivery.status == "OUTCOME_UNKNOWN" {
                report_unconfirmed_handoff_close(TAB_NAMES[slot], &delivery);
            }
            tab.handoff_result = Some(delivery);
            tab.handoff = None;
            redraw |= slot == self.selected;
        }
        if redraw {
            self.show_recording(cx);
        }
    }

    fn recording_action(&mut self, cx: &mut Cx, actions: &Actions) -> bool {
        let tab = &self.tabs[self.selected];
        let active = tab.recording_active();
        let transfer = self.ui.button(cx, ids!(transfer_action)).clicked(actions);
        let review = self.ui.button(cx, ids!(review_recording)).clicked(actions);
        if review && let Some(result) = &tab.handoff_result {
            if let Err(error) = open_recording_folder(&result.directory) {
                self.ui
                    .label(cx, ids!(recording_status))
                    .set_text(cx, &format!("{} · {error}", result.status));
            }
            return true;
        }
        if review {
            if let Some(status) = self.tabs[self.selected].recording.as_mut()
                && let Some(directory) = &status.directory
                && let Err(error) = open_recording_folder(directory)
            {
                status.message = format!("Review files · {} · {error}", directory.display());
                self.show_recording(cx);
            }
            return true;
        }
        if transfer && (tab.handoff.is_some() || tab.record_busy) {
            return true;
        }
        let editing = self
            .ui
            .check_box(cx, ids!(include_text))
            .changed(actions)
            .is_some()
            || self
                .ui
                .check_box(cx, ids!(include_frames))
                .changed(actions)
                .is_some()
            || self
                .ui
                .check_box(cx, ids!(include_tree))
                .changed(actions)
                .is_some();
        let description = self.ui.text_input(cx, ids!(recording_description)).text();
        if let Some(package) = &tab.prepared_handoff
            && (editing
                || description.trim() != package.description.trim()
                || !package.matches_options(ExportOptions {
                    text: self.ui.check_box(cx, ids!(include_text)).active(cx),
                    frames: self.ui.check_box(cx, ids!(include_frames)).active(cx),
                    tree: self.ui.check_box(cx, ids!(include_tree)).active(cx),
                }))
        {
            let tab = &mut self.tabs[self.selected];
            tab.prepared_handoff = None;
            if let Some(status) = &mut tab.recording {
                status.message = "Package selection changed · prepare again".into();
            }
            self.show_recording(cx);
        }
        let tab = &mut self.tabs[self.selected];
        if transfer && let Some(package) = tab.prepared_handoff.take() {
            match codex_handoff::start(package) {
                Ok(pending) => tab.handoff = Some(pending),
                Err(delivery) => tab.handoff_result = Some(delivery),
            }
            self.show_recording(cx);
            return true;
        }
        let screenshot = self.ui.button(cx, ids!(screenshot_action)).clicked(actions);
        let record = self.ui.button(cx, ids!(record_action)).clicked(actions);
        if (screenshot || record || transfer) && tab.recording_unverified() {
            self.show_recording(cx);
            return true;
        }
        let command = if screenshot {
            RecordingCommand::Screenshot
        } else if record {
            if active {
                RecordingCommand::Stop
            } else {
                RecordingCommand::Start
            }
        } else if transfer {
            if let Some(result) = &tab.handoff_result
                && matches!(result.status, "OUTCOME_UNKNOWN" | "RECEIVED")
            {
                self.show_recording(cx);
                return true;
            }
            let options = ExportOptions {
                text: self.ui.check_box(cx, ids!(include_text)).active(cx),
                frames: self.ui.check_box(cx, ids!(include_frames)).active(cx),
                tree: self.ui.check_box(cx, ids!(include_tree)).active(cx),
            };
            let Some(directory) = tab
                .recording
                .as_ref()
                .and_then(|status| status.recording_directory.clone())
            else {
                self.ui
                    .label(cx, ids!(recording_status))
                    .set_text(cx, "Select a stopped recording to prepare");
                return true;
            };
            RecordingCommand::Export {
                directory,
                description,
                options,
            }
        } else {
            return false;
        };
        if tab.record_busy {
            return true;
        }
        self.clear_human_focus(cx);
        let tab = &mut self.tabs[self.selected];
        tab.request_recording(command);
        self.show_recording(cx);
        self.drive_selected(cx);
        true
    }

    fn queue(&mut self, cx: &mut Cx, slot: usize, job: Job) {
        self.queue_with_worker(cx, slot, job, Worker::start);
    }

    fn queue_with_worker(
        &mut self,
        cx: &mut Cx,
        slot: usize,
        job: Job,
        start_worker: impl FnOnce() -> std::io::Result<Worker>,
    ) {
        let explorer_job = job.is_explorer();
        if job.requires_existing_connection() && self.worker.is_none() {
            if explorer_job {
                self.explorer.waiting = false;
                self.explorer_status(cx, "Original MSS connection is unavailable.");
                return;
            }
            let error = if matches!(job, Job::Preview { .. }) {
                "MSS · TRANSPORT_LOST · Original connection is unavailable"
            } else {
                "MSS · CLEANUP_PENDING · Original connection is unavailable"
            };
            if job.is_owner_cleanup_recheck() {
                self.tabs[slot].mark_owner_close_unverified(error.into());
            } else {
                self.tabs[slot].set_session_error(error.into());
            }
            if slot == self.selected {
                self.show_selected(cx);
            }
            return;
        }
        let worker = match &mut self.worker {
            Some(worker) => worker,
            None => match start_worker() {
                Ok(worker) => self.worker.insert(worker),
                Err(error) => {
                    let error =
                        format!("MSS · NOT_DISPATCHED · Desktop worker could not start: {error}");
                    let tab = &mut self.tabs[slot];
                    if explorer_job {
                        self.explorer.waiting = false;
                        self.explorer_status(cx, &error);
                        return;
                    } else if matches!(job, Job::Recording { .. }) {
                        tab.recording_failed(error);
                    } else {
                        tab.set_session_error(error);
                    }
                    if slot == self.selected {
                        self.show_selected(cx);
                    }
                    return;
                }
            },
        };
        match self.tabs[slot].submit_job(worker, slot, job) {
            Ok(()) => {
                self.pending = Some(slot);
                self.pending_timer = cx.start_timeout(DESKTOP_PENDING_TIMEOUT);
            }
            Err(WorkerSubmitError::Closed) => self.invalidate_worker_session(
                cx,
                "MSS · TRANSPORT_LOST · Desktop worker stopped",
                Some(slot),
            ),
            Err(WorkerSubmitError::Busy) if explorer_job => {
                self.explorer.waiting = false;
                self.explorer_status(cx, "The MSS connection is busy. Try again.");
            }
            Err(WorkerSubmitError::Busy) if slot == self.selected => self.show_selected(cx),
            Err(WorkerSubmitError::Busy) => {}
        }
    }

    fn stable_preview_observation(&self) -> Option<Instant> {
        let tab = &self.tabs[self.selected];
        let size = self.viewport?;
        tab.session.as_ref()?;
        let frame = tab.frame.as_ref()?;
        if tab.hidden
            || tab.close_requested
            || tab.detach_requested
            || tab.owner_close_recovery.is_some()
            || tab.error.is_some()
            || tab.preview_recovery.is_some()
        {
            return None;
        }
        let stable = match frame.resize {
            Some(geometry) => geometry.requested == size && !tab.resync,
            // Passive frames can keep polling while automatic resize is unavailable.
            None => !tab.automatic_resize_allowed(size),
        };
        tab.preview_observed_at.filter(|_| stable)
    }

    fn schedule_refresh(&mut self, cx: &mut Cx, previous_observation: Option<Instant>) {
        let unchanged = previous_observation
            .filter(|observed| self.stable_preview_observation() == Some(*observed));
        let delay = if let Some(observed) = unchanged {
            if self.debounce.0 != 0 {
                return;
            }
            stable_preview_wait(observed, Instant::now()).as_secs_f64()
        } else if self.tabs[self.selected].frame.is_some() {
            LIVE_PREVIEW_INTERVAL.as_secs_f64()
        } else {
            0.12
        };
        cx.stop_timer(self.debounce);
        self.debounce = cx.start_timeout(delay);
    }

    fn drive_selected(&mut self, cx: &mut Cx) {
        if self.close_deadline.is_some() || self.pending.is_some() {
            return;
        }
        if let Some((slot, job)) = take_next_lifecycle_job(&mut self.tabs) {
            self.queue(cx, slot, job);
            return;
        }
        if let Some(slot) = self
            .tabs
            .iter()
            .position(|tab| tab.record_request.is_some())
        {
            let tab = &mut self.tabs[slot];
            if let Some(command) = tab.record_request.take() {
                let session = tab.session.clone();
                self.queue(cx, slot, Job::Recording { session, command });
                return;
            }
        }
        if self.press.is_none()
            && let Some(size) = self.viewport
            && let Some(job) = due_preview_before_input(
                &mut self.tabs[self.selected],
                self.selected,
                size,
                &self.human_inputs,
                Instant::now(),
            )
        {
            self.queue(cx, self.selected, job);
            return;
        }
        while let Some((view, event)) = self.human_inputs.pop_front() {
            let valid = if event.requires_drawn_coordinates() {
                self.current_drawn_input(cx)
                    .is_some_and(|drawn| drawn.view == view)
            } else {
                self.drawn_input
                    .as_ref()
                    .is_some_and(|drawn| drawn.view.same_target(&view))
                    && self
                        .displayed_input_view()
                        .is_some_and(|current| current.same_target(&view))
            };
            if valid && let Some(session) = self.tabs[view.slot].session.clone() {
                self.queue(
                    cx,
                    view.slot,
                    Job::Input {
                        session,
                        geometry: view.geometry,
                        frame_sequence: view.frame_sequence,
                        event,
                    },
                );
                return;
            }
        }
        let profile = tab_profile(self.selected);
        let tab = &mut self.tabs[self.selected];
        if std::mem::take(&mut tab.discover_requested) {
            self.queue(cx, self.selected, Job::Discover(profile));
            return;
        }
        if tab.attach_requested.is_some() {
            if let Some(id) = take_attach_request(&mut self.tabs, self.selected) {
                self.queue(cx, self.selected, Job::Attach { id, profile });
            } else {
                self.show_selected(cx);
            }
            return;
        }
        if std::mem::take(&mut tab.launch_requested)
            && tab.can_connect()
            && let Some(profile) = profile
        {
            self.queue(cx, self.selected, Job::Launch(profile));
            return;
        }
        if let Some((slot, job)) = self.explorer.queued.take() {
            if let Job::SaveFromExplorer(choice) = &job
                && !self.explorer_target_current(slot, &choice.target.session)
            {
                self.explorer_status(
                    cx,
                    "Save cancelled because the original Writer app is no longer selected.",
                );
                return;
            }
            self.explorer.waiting = true;
            self.queue(cx, slot, job);
        } else if let Some(job) = self.viewport.and_then(|size| refresh_job(tab, size)) {
            self.queue(cx, self.selected, job);
        }
    }

    fn explorer_target_current(&self, slot: usize, session: &Session) -> bool {
        let tab = &self.tabs[slot];
        self.selected == slot
            && tab_profile(slot) == Some("rudraoffice")
            && !tab.hidden
            && !tab.close_requested
            && !tab.detach_requested
            && !tab.has_unresolved_outcome()
            && session.owner
            && tab.session.as_ref() == Some(session)
    }

    fn explorer_status(&self, cx: &mut Cx, message: &str) {
        self.ui
            .label(cx, ids!(explorer_status))
            .set_text(cx, message);
        self.ui.redraw(cx);
    }

    fn request_explorer(&mut self, cx: &mut Cx, save: bool) {
        if self.explorer.waiting || self.explorer.queued.is_some() || self.explorer.dialog.is_some()
        {
            self.explorer_status(cx, "An MSS Explorer request is already active.");
            return;
        }
        let session = if save {
            let Some(session) = self.tabs[self.selected]
                .session
                .as_ref()
                .filter(|session| self.explorer_target_current(self.selected, session))
            else {
                self.explorer_status(cx, "Select an owned Writer app before saving.");
                return;
            };
            Some(session.clone())
        } else {
            None
        };
        self.explorer.queued = Some((self.selected, Job::PrepareExplorer(session)));
        self.explorer_status(
            cx,
            if save {
                "Preparing Save document…"
            } else {
                "Opening MSS Explorer…"
            },
        );
        self.drive_selected(cx);
    }

    fn explorer_ready(&mut self, cx: &mut Cx, slot: usize, result: Result<ExplorerDialog, String>) {
        self.explorer.waiting = false;
        match result {
            Ok(dialog)
                if dialog
                    .target()
                    .is_none_or(|target| self.explorer_target_current(slot, &target.session)) =>
            {
                self.explorer.dialog = Some((slot, dialog));
                self.explorer.timer = cx.start_timeout(0.12);
                self.explorer_status(cx, "MSS Explorer is open.");
            }
            Ok(_) => self.explorer_status(
                cx,
                "Save cancelled because the original Writer app is no longer selected.",
            ),
            Err(error) => self.explorer_status(cx, &error),
        }
    }

    fn poll_explorer(&mut self, cx: &mut Cx) {
        self.explorer.timer = Timer::default();
        let Some((slot, mut dialog)) = self.explorer.dialog.take() else {
            return;
        };
        if let Some(target) = dialog.target()
            && !self.explorer_target_current(slot, &target.session)
        {
            self.explorer_status(
                cx,
                "Save cancelled because the original Writer app is no longer selected.",
            );
            return;
        }
        match dialog.poll() {
            Ok(ExplorerOutcome::Pending) => {
                self.explorer.dialog = Some((slot, dialog));
                self.explorer.timer = cx.start_timeout(0.12);
            }
            Ok(ExplorerOutcome::Finished(Some(choice))) => {
                self.explorer.queued = Some((slot, Job::SaveFromExplorer(choice)));
                self.explorer_status(cx, "Saving the Writer document…");
                self.drive_selected(cx);
            }
            Ok(ExplorerOutcome::Finished(None)) => self.explorer_status(cx, "MSS Explorer closed."),
            Err(error) => self.explorer_status(cx, &error),
        }
    }

    fn reset_explorer(&mut self, cx: &mut Cx) {
        cx.stop_timer(self.explorer.timer);
        self.explorer = ExplorerView::default();
    }

    fn show_selected(&mut self, cx: &mut Cx) {
        self.show_recording(cx);
        let tab = &self.tabs[self.selected];
        let outcome_unresolved = tab.has_unresolved_outcome();
        let label = self.ui.label(cx, ids!(viewer_status));
        let image = self.ui.image(cx, ids!(preview));
        let name = TAB_NAMES[self.selected];
        let session = tab.session.as_ref().filter(|_| !tab.hidden);
        let cleanup_id = tab.pending_attachment_cleanup.as_deref();
        self.ui.label(cx, ids!(viewer_app_id)).set_text(
            cx,
            cleanup_id
                .or_else(|| {
                    tab.pending_owned_launch
                        .as_ref()
                        .map(|launch| launch.id.as_str())
                })
                .or_else(|| session.map(|session| session.id.as_str()))
                .unwrap_or(""),
        );
        self.ui.button(cx, ids!(detach_view)).set_text(
            cx,
            if tab.can_finish_attachment_cleanup() {
                "Finish detach"
            } else if cleanup_id.is_some() {
                "Detach unverified"
            } else {
                "Detach view"
            },
        );
        self.ui.button(cx, ids!(close_tab)).set_text(
            cx,
            match tab.owner_close_recovery {
                None => "Close selected app",
                Some(OwnerCloseRecovery::AwaitingCheck) => "Check cleanup",
                Some(OwnerCloseRecovery::CheckRequested) => "Check queued",
                Some(OwnerCloseRecovery::Checking) => "Checking cleanup…",
                Some(OwnerCloseRecovery::Unverified) => "Close unverified",
            },
        );
        let shared = tab
            .discovered
            .iter()
            .map(|(id, pid)| format!("{id} (PID {pid})"))
            .collect::<Vec<_>>()
            .join("    ");
        self.ui.label(cx, ids!(shared_apps)).set_text(cx, &shared);
        if self.close_deadline.is_some() {
            label.set_text(cx, "MSS · Closing Desktop and checking router exit");
        } else if session.is_some()
            && tab.error.is_none()
            && let Some(frame) = tab.frame.as_ref().filter(|frame| {
                frame.resize.as_ref().map_or(
                    outcome_unresolved
                        || tab.resize_storage_refusal.is_some()
                        || tab.recovered_frame_without_geometry
                        || !session.is_some_and(|session| session.resize_allowed),
                    |geometry| Some(geometry.requested) == self.viewport,
                )
            })
        {
            let same_image = self
                .displayed
                .as_ref()
                .is_some_and(|(slot, hash)| *slot == self.selected && *hash == frame.sha256);
            if same_image && frame.resize.is_none() && !outcome_unresolved {
                return;
            }
            if tab.texture.is_some() {
                if !same_image {
                    image.set_texture(cx, tab.texture.clone());
                }
                self.displayed = Some((self.selected, frame.sha256.clone()));
                let pid = tab
                    .session
                    .as_ref()
                    .expect("a frame has an owning session")
                    .pid;
                let [pixels_wide, pixels_high] = frame.pixels;
                let text = if let Some(geometry) = &frame.resize {
                    let [width, height] = geometry.layout;
                    format!(
                        "{name} · PID {pid} · {width:.1} × {height:.1} pt · {pixels_wide} × {pixels_high} px · DPI ×{:.2}",
                        geometry.dpi
                    )
                } else {
                    format!("{name} · PID {pid} · {pixels_wide} × {pixels_high} px · просмотр")
                };
                let text = if let Some(error) = &tab.input_error {
                    format!("{text} · {error}")
                } else if !outcome_unresolved
                    && frame.resize.is_some()
                    && session.is_some_and(|session| session.input_allowed)
                {
                    if frame.sequence.allows_pointer() {
                        format!("{text} · Click preview to send input")
                    } else {
                        format!("{text} · Waiting for a fresh input frame")
                    }
                } else {
                    text
                };
                let text = if let Some((_, code)) = tab.resize_storage_refusal {
                    format!("{text} · {code}")
                } else {
                    text
                };
                let text = tab.describe_unresolved_outcome(text, tab.input_error.as_deref());
                label.set_text(cx, &text);
                self.ui.redraw(cx);
                return;
            }
            label.set_text(cx, &format!("{name} · no decoded frame"));
        } else {
            let fallback =
                if let Some((_, code)) = tab.resize_storage_refusal.filter(|_| session.is_some()) {
                    format!("MSS · {code} · Waiting for preview")
                } else if session.is_some() {
                    "waiting for a native frame".into()
                } else {
                    "view disconnected".into()
                };
            let status = tab.error_status(fallback);
            label.set_text(cx, &format!("{name} · {status}"));
        }
        self.displayed = None;
        image.set_texture(cx, None);
        self.ui.redraw(cx);
    }

    fn select(&mut self, cx: &mut Cx, slot: usize) {
        let previous_observation = if self.selected == slot {
            self.stable_preview_observation()
        } else {
            None
        };
        if self.selected != slot {
            self.clear_human_focus(cx);
            self.drawn_input = None;
            self.tabs[self.selected].recording_description =
                self.ui.text_input(cx, ids!(recording_description)).text();
            self.ui
                .text_input(cx, ids!(recording_description))
                .set_text(cx, &self.tabs[slot].recording_description);
            self.reset_export_options(cx);
            self.tabs[slot].resync = self.tabs[slot].preview_recovery.is_none();
        }
        self.selected = slot;
        if self.pending != Some(slot) {
            self.tabs[slot].request_preview_recovery();
        }
        if !self.tabs[slot].detach_requested && self.pending != Some(slot) {
            self.tabs[slot].hidden = false;
        }
        self.show_selected(cx);
        self.schedule_refresh(cx, previous_observation);
    }

    fn invalidate_worker_session(
        &mut self,
        cx: &mut Cx,
        failure: &str,
        failed_slot: Option<usize>,
    ) {
        let pending = self.pending.take();
        cx.stop_timer(self.pending_timer);
        self.clear_human_focus(cx);
        self.drawn_input = None;
        if self.explorer.waiting || self.explorer.queued.is_some() || self.explorer.dialog.is_some()
        {
            self.reset_explorer(cx);
            self.explorer_status(cx, failure);
        }
        invalidate_worker_tabs(&mut self.tabs, failed_slot.or(pending), failure);
        self.show_selected(cx);
    }

    fn has_pending_handoffs(&self) -> bool {
        self.tabs.iter().any(|tab| tab.handoff.is_some())
    }

    fn cancel_handoffs(&self) {
        for pending in self.tabs.iter().filter_map(|tab| tab.handoff.as_ref()) {
            pending.cancel();
        }
    }

    fn begin_close(&mut self, cx: &mut Cx) {
        self.close_deadline = Some(Instant::now() + DESKTOP_CLOSE_TIMEOUT);
        self.reset_explorer(cx);
        self.cancel_handoffs();
        if let Some(worker) = self.worker.as_mut() {
            worker.stop();
        }
        if let Some(slot) = self.pending
            && let Some(reply) = self
                .worker
                .as_ref()
                .and_then(|worker| worker.try_receive().ok().flatten())
                .filter(|reply| reply.slot == slot)
        {
            // The worker can finish before its signal reaches the window.
            self.apply_completion(cx, reply);
        }
        self.invalidate_worker_session(cx, "MSS · Closing Desktop", None);
        cx.stop_timer(self.debounce);
        self.debounce = cx.start_timeout(0.05);
    }

    fn poll_close(&mut self, cx: &mut Cx) {
        self.poll_handoffs(cx);
        let worker_pending = self
            .worker
            .as_ref()
            .is_some_and(|worker| !worker.is_finished());
        if !worker_pending && let Some(Err(error)) = self.worker.take().map(Worker::finish) {
            remote_client::report_shutdown_error(format_args!("{error}"));
        }
        if worker_pending || self.has_pending_handoffs() {
            if self
                .close_deadline
                .is_none_or(|deadline| Instant::now() < deadline)
            {
                self.debounce = cx.start_timeout(0.05);
                return;
            }
            if worker_pending {
                self.worker.take();
                remote_client::report_shutdown_error(format_args!(
                    "{}",
                    desktop_close_timeout_message(&self.tabs)
                ));
            }
            for (tab, name) in self.tabs.iter_mut().zip(TAB_NAMES) {
                if let Some(pending) = tab.handoff.take() {
                    let delivery = pending
                        .unconfirmed("Desktop closed before observing the Codex handoff result.");
                    report_unconfirmed_handoff_close(name, &delivery);
                    tab.handoff_result = Some(delivery);
                }
            }
        }
        cx.quit();
    }

    fn handle_pending_timeout(&mut self, cx: &mut Cx, ready: Option<Completion>) {
        let Some(slot) = self.pending else {
            return;
        };
        if let Some(reply) = ready
            && reply.slot == slot
        {
            // Completion can enqueue the next job with its own deadline.
            self.apply_completion(cx, reply);
            return;
        }
        if let Some(worker) = self.worker.as_mut() {
            worker.stop();
        }
        self.invalidate_worker_session(
            cx,
            "MSS · OUTCOME_UNKNOWN · Desktop job timed out; reopen Desktop",
            None,
        );
    }

    fn complete(&mut self, cx: &mut Cx) {
        let reply = match self.worker.as_ref().map(Worker::try_receive) {
            Some(Ok(Some(reply))) => reply,
            Some(Err(())) => {
                self.invalidate_worker_session(
                    cx,
                    "MSS · TRANSPORT_LOST · Desktop worker stopped",
                    None,
                );
                return;
            }
            _ => return,
        };
        self.apply_completion(cx, reply);
    }

    fn apply_completion(&mut self, cx: &mut Cx, reply: Completion) {
        let Some(slot) = self.pending.take() else {
            return;
        };
        cx.stop_timer(self.pending_timer);
        let previous_observation = self.stable_preview_observation();
        let mut repaint_selected = true;
        let mut explorer_ready = None;
        let mut explorer_saved = None;
        let mut input_failed = false;
        let mut pointer_invalidated = false;
        let mut preview_failed = false;
        let mut control_dropped = false;
        if reply.slot != slot {
            let tab = &mut self.tabs[slot];
            if tab.record_busy && tab.record_request.is_none() {
                tab.invalidate_recording();
            }
            tab.preview_recovery = None;
            if tab.owner_close_recovery == Some(OwnerCloseRecovery::Checking) {
                tab.mark_owner_close_unverified(
                    "MSS · OUTCOME_UNKNOWN · Cleanup reply did not match the pending tab".into(),
                );
            } else {
                tab.error = Some("MSS reply did not match the pending tab".into());
            }
        } else {
            let duplicate_pending_launch = matches!(
                &reply.result,
                Ok(Reply::OwnedLaunchCleanupPending(launch)
                    | Reply::OwnedLaunchCleanupUnverified { launch, .. })
                    if self.tabs.iter().enumerate()
                        .any(|(index, tab)| index != slot && tab.holds_app(&launch.id))
            );
            let tab = &mut self.tabs[slot];
            match reply.result {
                Ok(Reply::Connected(session)) if tab.can_connect() => {
                    tab.session = Some(session);
                    tab.unresolved_outcome = None;
                    tab.preview_recovery = None;
                    tab.resize_storage_refusal = None;
                    tab.input_geometry_stale = false;
                    tab.resync = true;
                    tab.recording = None;
                    tab.recording_issue = None;
                    tab.prepared_handoff = None;
                    if tab.handoff.is_none() {
                        tab.handoff_result = None;
                    }
                    tab.recording_description.clear();
                    if slot == self.selected {
                        self.ui
                            .text_input(cx, ids!(recording_description))
                            .set_text(cx, "");
                        self.reset_export_options(cx);
                    }
                }
                Ok(Reply::OwnedLaunchCleanupPending(launch))
                    if !duplicate_pending_launch && tab.can_connect() =>
                {
                    tab.remember_pending_owned_launch(launch);
                }
                Ok(Reply::OwnedLaunchCleanupUnverified { launch, error })
                    if !duplicate_pending_launch && tab.can_connect() =>
                {
                    tab.reserve_owned_launch(launch);
                    tab.remember_unresolved_outcome(&error);
                    tab.mark_owner_close_unverified(error);
                }
                Ok(Reply::OwnedLaunchCleanupSettled { launch, error })
                    if tab.owner_close_recovery == Some(OwnerCloseRecovery::Checking)
                        && tab.pending_owned_launch.as_ref() == Some(&launch) =>
                {
                    tab.finish_disconnection(None, error);
                }
                Ok(
                    Reply::Connected(_)
                    | Reply::OwnedLaunchCleanupPending(_)
                    | Reply::OwnedLaunchCleanupUnverified { .. }
                    | Reply::OwnedLaunchCleanupSettled { .. },
                ) => {
                    tab.mark_owner_close_unverified(
                        "MSS · OUTCOME_UNKNOWN · Admission or cleanup result did not match this tab".into(),
                    );
                }
                Ok(Reply::AttachmentCleanupPending { id, recording }) => {
                    tab.remember_attachment_cleanup(id, None, recording);
                }
                Ok(Reply::AttachmentReleased(id)) => {
                    tab.confirm_attachment_release(&id);
                }
                Ok(Reply::AttachmentUnverified {
                    id,
                    error,
                    recording,
                }) => {
                    tab.remember_attachment_cleanup(id, Some(error), recording);
                }
                Ok(
                    Reply::Frame(..)
                    | Reply::PreviewDowngraded { .. }
                    | Reply::PreviewUnavailable { .. },
                ) if !tab.accepts_recovery_frame() => {
                    repaint_selected = false;
                }
                Ok(Reply::Frame(frame, image)) => {
                    tab.install_frame(cx, frame, image);
                    if tab.preview_recovery.take().is_some() {
                        tab.error = None;
                    }
                    tab.resync = false;
                }
                Ok(Reply::ExplorerReady(result)) => explorer_ready = Some(result),
                Ok(Reply::ExplorerSaved(result)) => explorer_saved = Some(result),
                Ok(Reply::Discovered(apps)) => {
                    if slot == self.selected
                        && let [(id, _)] = apps.as_slice()
                    {
                        self.ui.text_input(cx, ids!(app_id_input)).set_text(cx, id);
                    }
                    tab.discovered = apps;
                }
                Ok(Reply::PreviewUnchanged { sha256, sequence })
                    if tab
                        .frame
                        .as_ref()
                        .is_some_and(|frame| frame.sha256 == sha256) =>
                {
                    tab.preview_observed_at = Some(Instant::now());
                    pointer_invalidated = tab.update_frame_sequence(sequence);
                    repaint_selected = pointer_invalidated
                        || !self
                            .displayed
                            .as_ref()
                            .is_some_and(|(shown, hash)| *shown == slot && *hash == sha256);
                }
                Ok(Reply::PreviewUnchanged { .. }) => repaint_selected = false,
                Ok(Reply::PreviewMappingChanged { session, requested }) => {
                    let viewport = if slot == self.selected {
                        self.viewport
                    } else {
                        None
                    };
                    preview_failed =
                        tab.complete_preview_mapping_change(&session, requested, viewport);
                }
                Ok(Reply::PreviewDowngraded {
                    frame,
                    resize_allowed,
                    verified_resize,
                    recording,
                }) => {
                    if let Some((frame, image)) = frame {
                        tab.install_frame(cx, frame, image);
                        if verified_resize {
                            tab.resync = false;
                        }
                    }
                    tab.downgrade_preview(resize_allowed);
                    if tab.preview_recovery.take().is_some() {
                        tab.error = None;
                    }
                    if recording.is_some() {
                        tab.recording = recording;
                    }
                    control_dropped = true;
                }
                Ok(Reply::PreviewUnavailable {
                    code,
                    previous_resize,
                    recording,
                }) => {
                    tab.frame = None;
                    tab.texture = None;
                    tab.error = Some(format!(
                        "MSS · {code} · Select this tab to read a new frame"
                    ));
                    if !matches!(
                        tab.preview_recovery,
                        Some(PreviewRecovery::ResizeReadback { .. })
                    ) {
                        tab.preview_recovery = Some(PreviewRecovery::CaptureUnavailable {
                            previous_resize,
                            requested: false,
                        });
                    }
                    preview_failed = true;
                    if recording.is_some() {
                        tab.recording = recording;
                    }
                }
                Ok(Reply::ResizeStorageRefused {
                    session,
                    requested,
                    code,
                }) => {
                    preview_failed = tab.complete_resize_storage_refusal(&session, requested, code);
                    repaint_selected = preview_failed;
                }
                Ok(Reply::ResizeReadbackUnavailable {
                    session,
                    error,
                    recording,
                }) => {
                    preview_failed = tab.begin_resize_readback_recovery(session, error, recording);
                    repaint_selected = preview_failed;
                }
                Ok(Reply::InputControlLost {
                    session,
                    error,
                    recording,
                }) => {
                    if !session.owner && tab.session.as_ref() == Some(&session) {
                        tab.downgrade_preview(false);
                        tab.complete_input(Err(error), recording);
                        control_dropped = true;
                    } else {
                        repaint_selected = false;
                    }
                }
                Ok(Reply::Input { result, recording }) => {
                    let stale_frame = result
                        .as_ref()
                        .err()
                        .is_some_and(|error| error == remote_client::STALE_INPUT_FRAME);
                    if result.as_ref().err().map(String::as_str)
                        == Some(remote_client::STALE_INPUT_GEOMETRY)
                    {
                        tab.input_geometry_stale = true;
                        pointer_invalidated = true;
                    }
                    // Even an acknowledged input advances the FIFO, so wait for another draw
                    // before staging a pointer gesture on this image.
                    if (stale_frame || result.is_ok())
                        && tab.frame.as_ref().is_some_and(|frame| {
                            matches!(frame.sequence, FrameSequence::Observed(_))
                        })
                    {
                        tab.update_frame_sequence(FrameSequence::Unverified);
                        pointer_invalidated = true;
                    }
                    // A refused click may have been the basis for later queued text.
                    input_failed = tab.complete_input(result, recording);
                }
                Ok(Reply::Prepared { status, package }) => {
                    tab.record_busy = false;
                    tab.recording = Some(status);
                    tab.prepared_handoff = Some(package);
                    if tab.handoff.is_none() {
                        tab.handoff_result = None;
                    }
                }
                Ok(Reply::Recording(result)) => {
                    tab.record_busy = false;
                    match result {
                        Ok(status) => {
                            if status.active
                                && tab.hidden
                                && tab.session.as_ref().is_some_and(|session| session.owner)
                            {
                                tab.request_recording(RecordingCommand::Stop);
                            }
                            if tab.accept_recording_status(status) && slot == self.selected {
                                self.reset_export_options(cx);
                            }
                        }
                        Err(failure) => {
                            if let (Some(status), Some(active)) =
                                (&mut tab.recording, failure.active)
                            {
                                status.active = active;
                            }
                            tab.recording_failed(failure.message);
                        }
                    }
                }
                Ok(Reply::Disconnected { recording, error })
                    if tab.pending_owned_launch.is_none() =>
                {
                    tab.finish_disconnection(recording, error);
                }
                Ok(Reply::Disconnected { .. }) => {
                    tab.mark_owner_close_unverified(
                        "MSS · OUTCOME_UNKNOWN · Missing launch cleanup identity".into(),
                    );
                }
                Ok(Reply::OwnedCloseUnconfirmed { error, recording }) => {
                    tab.remember_unconfirmed_close(error, recording);
                }
                Ok(Reply::OwnedCloseCheckUnverified(error)) => {
                    tab.mark_owner_close_unverified(error);
                }
                Ok(Reply::SessionError { error, recording }) => {
                    tab.set_session_error(error);
                    if recording.is_some() {
                        tab.recording = recording;
                    }
                }
                Err(error) if tab.owner_close_recovery == Some(OwnerCloseRecovery::Checking) => {
                    tab.mark_owner_close_unverified(error);
                }
                Err(error) => {
                    tab.set_session_error(error);
                }
            }
        }
        if let Some(failure) = &reply.failure {
            self.invalidate_worker_session(cx, failure, (reply.slot == slot).then_some(slot));
            return;
        }
        if self.close_deadline.is_some() {
            return;
        }
        if let Some(result) = explorer_ready {
            self.explorer_ready(cx, slot, result);
        }
        if let Some(result) = explorer_saved {
            self.explorer.waiting = false;
            match result {
                Ok(message) => self.explorer_status(cx, &message),
                Err(error) => {
                    if is_outcome_unknown(&error) {
                        self.tabs[slot].set_session_error(error.clone());
                    }
                    self.explorer_status(cx, &error);
                }
            }
        }
        if pointer_invalidated {
            self.clear_pointer_input(slot);
        }
        if slot == self.selected && repaint_selected {
            if input_failed || preview_failed || control_dropped {
                self.clear_human_focus(cx);
                self.drawn_input = None;
            }
            if control_dropped {
                self.displayed = None;
            }
            self.show_selected(cx);
        }
        // A close/detach queued while a preview was in flight need not wait for the timer.
        if lifecycle_requested(&self.tabs).is_some()
            || self.explorer.queued.is_some()
            || !self.human_inputs.is_empty()
            || self.tabs.iter().any(|tab| tab.record_request.is_some())
        {
            self.drive_selected(cx);
        }
        let previous_observation = if slot == self.selected && control_dropped {
            None
        } else {
            previous_observation
        };
        self.schedule_refresh(cx, previous_observation);
    }
}

fn open_recording_folder(directory: &std::path::Path) -> Result<(), String> {
    #[cfg(windows)]
    {
        let explorer = std::env::var_os("SystemRoot")
            .map(std::path::PathBuf::from)
            .map(|root| root.join("explorer.exe"))
            .filter(|path| path.is_absolute() && path.is_file())
            .ok_or("Windows Explorer is unavailable")?;
        std::process::Command::new(explorer)
            .arg(directory)
            .spawn()
            .map_err(|error| error.to_string())?;
        Ok(())
    }
    #[cfg(not(windows))]
    {
        Err(format!("Open {} in your file manager", directory.display()))
    }
}

fn tab_profile(slot: usize) -> Option<&'static str> {
    match slot {
        AI_CAD_TAB => Some("ai-cad"),
        OTHER_APP_TAB => None,
        _ => Some("rudraoffice"),
    }
}

fn viewport_points(size: DVec2) -> Option<[u32; 2]> {
    let width = size.x.floor();
    let height = size.y.floor();
    if (1.0..=16384.0).contains(&width) && (1.0..=16384.0).contains(&height) {
        Some([width as u32, height as u32])
    } else {
        None
    }
}

impl MatchEvent for App {
    fn handle_actions(&mut self, cx: &mut Cx, actions: &Actions) {
        if self.ui.button(cx, ids!(save_document)).clicked(actions) {
            self.request_explorer(cx, true);
            return;
        }
        if self.ui.button(cx, ids!(browse_files)).clicked(actions) {
            self.request_explorer(cx, false);
            return;
        }
        if self.recording_action(cx, actions) {
            return;
        }
        if self.ui.button(cx, ids!(first_tab)).clicked(actions) {
            self.select(cx, 0);
        } else if self.ui.button(cx, ids!(second_tab)).clicked(actions) {
            self.select(cx, 1);
        } else if self.ui.button(cx, ids!(cad_tab)).clicked(actions) {
            self.select(cx, AI_CAD_TAB);
        } else if self.ui.button(cx, ids!(shared_tab)).clicked(actions) {
            self.select(cx, OTHER_APP_TAB);
        } else {
            let tab = &mut self.tabs[self.selected];
            if self.ui.button(cx, ids!(discover_app)).clicked(actions) {
                tab.discover_requested = true;
            } else if self.ui.button(cx, ids!(attach_app)).clicked(actions)
                && tab.can_connect()
                && self.pending != Some(self.selected)
            {
                let id = self.ui.text_input(cx, ids!(app_id_input)).text();
                tab.error = None;
                tab.hidden = false;
                tab.attach_requested = Some(id.trim().to_owned());
                tab.launch_requested = false;
            } else if self.ui.button(cx, ids!(launch_app)).clicked(actions)
                && tab_profile(self.selected).is_some()
                && tab.can_connect()
                && self.pending != Some(self.selected)
            {
                tab.error = None;
                tab.hidden = false;
                tab.launch_requested = true;
                tab.attach_requested = None;
            } else if self.ui.button(cx, ids!(detach_view)).clicked(actions) {
                tab.hidden = true;
                if tab.session.as_ref().is_some_and(|session| session.owner)
                    && tab.recording_active()
                {
                    tab.request_recording(RecordingCommand::Stop);
                }
                tab.request_detach(self.pending == Some(self.selected));
                tab.launch_requested = false;
                tab.attach_requested = None;
                self.clear_human_focus(cx);
                self.drawn_input = None;
                self.show_selected(cx);
            } else if self.ui.button(cx, ids!(close_tab)).clicked(actions) {
                let requested = if tab.owner_close_recovery.is_some() {
                    tab.request_owner_close_check(self.pending == Some(self.selected))
                } else {
                    tab.request_close()
                };
                if !requested {
                    return;
                }
                self.clear_human_focus(cx);
                self.drawn_input = None;
                self.drive_selected(cx);
                self.show_selected(cx);
                return;
            } else {
                return;
            }
            self.drive_selected(cx);
        }
    }
}

impl AppMain for App {
    fn script_mod(vm: &mut ScriptVm) -> ScriptValue {
        crate::makepad_widgets::script_mod(vm);
        self::script_mod(vm)
    }

    fn handle_event(&mut self, cx: &mut Cx, event: &Event) {
        if self.close_deadline.is_some() || self.worker.is_some() || self.has_pending_handoffs() {
            match event {
                Event::WindowCloseRequested(request) => request.accept_close.set(false),
                Event::QuitRequested(request) => request.handle(),
                _ => {}
            }
            if matches!(
                event,
                Event::WindowCloseRequested(_) | Event::QuitRequested(_)
            ) {
                if self.close_deadline.is_none() {
                    self.begin_close(cx);
                }
                return;
            }
        }
        if self.close_deadline.is_none() {
            self.handle_human_input(cx, event);
            self.match_event(cx, event);
        }
        let input_draw = matches!(event, Event::Draw(_)).then(|| {
            (
                self.ui.image(cx, ids!(preview)).area(),
                self.displayed_input_view(),
            )
        });
        self.ui.handle_event(cx, event, &mut Scope::empty());
        match event {
            Event::Draw(_) if self.close_deadline.is_none() => {
                let points = viewport_points(self.ui.view(cx, ids!(viewport)).area().rect(cx).size);
                if self.viewport != points {
                    self.clear_human_focus(cx);
                    self.drawn_input = None;
                    self.viewport = points;
                    self.show_selected(cx);
                    self.schedule_refresh(cx, None);
                } else if let Some((prior_area, candidate)) = input_draw {
                    self.record_input_draw(cx, prior_area, candidate);
                }
            }
            Event::Timer(timer) if self.explorer.timer.is_timer(timer).is_some() => {
                self.poll_explorer(cx);
            }
            Event::Timer(timer) if self.pending_timer.is_timer(timer).is_some() => {
                if self.pending.is_some() {
                    // The worker sends the completion before it signals the UI.
                    let ready = self
                        .worker
                        .as_ref()
                        .and_then(|worker| worker.try_receive().ok().flatten());
                    self.handle_pending_timeout(cx, ready);
                }
            }
            Event::Timer(timer) if self.debounce.is_timer(timer).is_some() => {
                self.debounce = Timer::default();
                if self.close_deadline.is_some() {
                    self.poll_close(cx);
                } else {
                    self.drive_selected(cx);
                }
            }
            Event::Signal if self.close_deadline.is_none() => {
                self.complete(cx);
                self.poll_handoffs(cx);
            }
            Event::Shutdown => {
                self.cancel_handoffs();
                if let Some(mut worker) = self.worker.take() {
                    worker.stop();
                }
            }
            _ => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use makepad_widgets::makepad_platform::makepad_micro_serde::{DeJson, JsonValue};

    fn app_without_worker() -> App {
        App {
            ui: WidgetRef::default(),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: None,
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: None,
            debounce: Timer::default(),
            displayed: None,
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        }
    }

    #[test]
    fn desktop_close_observes_only_the_ready_completion_for_the_pending_tab() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        for ready_slot in [Some(0), Some(1), None] {
            let mut app = app_without_worker();
            let session = remote_client::owned_session_fixture();
            let mut neighbor = session.clone();
            neighbor.id = "app_00000000000000000000000000000002".into();
            app.tabs[0].session = Some(session.clone());
            app.tabs[1].session = Some(neighbor.clone());
            let recording = |active, directory: &str| RecordingStatus {
                active,
                message: if active { "Recording" } else { "Finalized" }.into(),
                directory: Some(directory.into()),
                recording_directory: Some(directory.into()),
            };
            app.tabs[0].recording = Some(recording(true, "selected-recording"));
            app.tabs[1].recording = Some(recording(true, "neighbor-recording"));
            // If a normal completion could drive the planner while closing, it would
            // submit this independent recording job.
            app.tabs[1].request_recording(RecordingCommand::Stop);
            app.pending = Some(0);
            app.pending_timer = cx.start_timeout(DESKTOP_PENDING_TIMEOUT);
            let reply = ready_slot.map(|slot| Completion {
                slot,
                result: Ok(Reply::Disconnected {
                    recording: Some(recording(false, "selected-recording")),
                    error: None,
                }),
                failure: None,
            });
            let (worker, jobs) = Worker::queued_completion_fixture(reply);
            app.worker = Some(worker);

            let event = Event::QuitRequested(QuitRequestedEvent::new(QuitReason::Menu));
            app.handle_event(&mut cx, &event);
            let Event::QuitRequested(request) = event else {
                unreachable!();
            };
            assert!(request.handled.get());
            assert!(app.close_deadline.is_some());
            assert_ne!(app.debounce.0, Timer::default().0);
            assert!(app.pending.is_none());
            assert!(matches!(
                jobs.try_recv(),
                Err(std::sync::mpsc::TryRecvError::Disconnected)
            ));
            app.worker.take().unwrap().finish().unwrap();

            let accepted = ready_slot == Some(0);
            let tab = &app.tabs[0];
            assert_eq!(tab.session.is_none(), accepted);
            assert_eq!(tab.recording.as_ref().unwrap().active, !accepted);
            assert_eq!(tab.recording_unverified(), !accepted);
            assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
            assert!(app.tabs[1].recording.as_ref().unwrap().active);
            let message = desktop_close_timeout_message(&app.tabs);
            assert_eq!(
                message.contains(&format!(
                    "RECORDING_FINALIZATION_UNVERIFIED ({})",
                    TAB_NAMES[0]
                )),
                !accepted
            );
            assert!(message.contains(&format!(
                "RECORDING_FINALIZATION_UNVERIFIED ({})",
                TAB_NAMES[1]
            )));
        }
    }

    #[test]
    fn desktop_close_handoff_waits_when_router_is_gone() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let (_sender, pending) = codex_handoff::Pending::fixture("package-a".into());
        app.tabs[0].handoff = Some(pending);

        let event = Event::QuitRequested(QuitRequestedEvent::new(QuitReason::Menu));
        app.handle_event(&mut cx, &event);
        let Event::QuitRequested(request) = event else {
            unreachable!();
        };
        assert!(request.handled.get(), "closing ignored the pending handoff");
        assert!(app.close_deadline.is_some());
        assert_ne!(app.debounce.0, Timer::default().0);
        app.poll_close(&mut cx);
        assert!(
            app.tabs[0]
                .handoff
                .as_ref()
                .unwrap()
                .cancellation_requested()
        );
    }

    #[test]
    fn desktop_close_handoff_accepts_a_ready_receipt_at_deadline() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let directory = std::path::PathBuf::from("reviewed-original-package");
        let (sender, pending) = codex_handoff::Pending::fixture(directory.clone());
        app.tabs[1].handoff = Some(pending);
        app.close_deadline = Some(Instant::now());
        sender
            .send(codex_handoff::Delivery {
                directory: directory.clone(),
                status: "RECEIVED",
                message: "A matching model-free receipt".into(),
            })
            .unwrap();

        app.poll_close(&mut cx);

        assert!(app.tabs[1].handoff.is_none());
        let result = app.tabs[1].handoff_result.as_ref().unwrap();
        assert_eq!(result.status, "RECEIVED");
        assert_eq!(result.directory, directory);
        assert!(app.tabs[0].handoff_result.is_none());
    }

    #[test]
    fn desktop_close_handoff_attributes_unknown_to_the_original_package() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let (_sender, pending) = codex_handoff::Pending::fixture("original-package".into());
        app.tabs[2].handoff = Some(pending);
        app.begin_close(&mut cx);
        app.close_deadline = Some(Instant::now());

        app.poll_close(&mut cx);

        assert!(!app.has_pending_handoffs());
        let result = app.tabs[2].handoff_result.as_ref().unwrap();
        assert_eq!(result.status, "OUTCOME_UNKNOWN");
        assert_eq!(result.directory, std::path::Path::new("original-package"));
        assert!(app.tabs[0].handoff_result.is_none());
    }

    #[test]
    fn desktop_close_handoff_disconnect_does_not_use_new_recording_directory() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let (sender, pending) = codex_handoff::Pending::fixture("reviewed-original-package".into());
        app.tabs[0].handoff = Some(pending);
        app.tabs[0].recording = Some(RecordingStatus {
            active: false,
            message: "Subsequent recording".into(),
            directory: Some("new-recording".into()),
            recording_directory: Some("new-recording".into()),
        });
        app.begin_close(&mut cx);
        drop(sender);

        app.poll_close(&mut cx);

        let result = app.tabs[0].handoff_result.as_ref().unwrap();
        assert_eq!(result.status, "OUTCOME_UNKNOWN");
        assert_eq!(
            result.directory,
            std::path::Path::new("reviewed-original-package")
        );
        assert!(!app.has_pending_handoffs());
    }

    #[cfg(windows)]
    pub(super) fn poll_close_fixture(worker: Worker, deadline: Instant) {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        app.worker = Some(worker);
        app.close_deadline = Some(deadline);
        app.poll_close(&mut cx);
        assert!(
            app.worker.is_none(),
            "completed or expired worker was retained"
        );
    }

    #[test]
    fn preview_texture_keeps_only_current_pixels_for_same_size_updates() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let context_bytes = cx.memory_report().texture_cpu_bytes;
        let (width, height) = (128, 96);
        let words = width * height;
        let pixels = [width as u32, height as u32];
        let geometry = ResizeGeometry {
            requested: pixels,
            layout: [width as f64, height as f64],
            dpi: 1.0,
        };
        app.viewport = Some(pixels);
        let session = remote_client::owned_session_fixture();
        let mut neighbor_session = session.clone();
        neighbor_session.id = "app_00000000000000000000000000000002".into();
        neighbor_session.pid += 1;
        app.tabs[0].session = Some(session);
        app.tabs[1].session = Some(neighbor_session);
        for (slot, pixel) in [0xff010203, 0xff040506].into_iter().enumerate() {
            app.tabs[slot].texture = Some(Texture::new_with_format(
                &mut cx,
                TextureFormat::VecBGRAu8_32 {
                    width,
                    height,
                    data: Some(vec![pixel; words]),
                    updated: TextureUpdated::Empty,
                },
            ));
            app.tabs[slot].replace_frame(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(geometry),
                pixels,
                sha256: format!("prior-{slot}"),
            });
        }
        let selected_id = app.tabs[0].texture.as_ref().unwrap().texture_id();
        let neighbor_id = app.tabs[1].texture.as_ref().unwrap().texture_id();
        let neighbor_revision = app.tabs[1].frame_revision;
        app.show_selected(&mut cx);
        assert_eq!(app.displayed, Some((0, "prior-0".into())));
        for (sequence, red) in [0x11u8, 0x33].into_iter().enumerate() {
            let sha256 = format!("current-{sequence}");
            let frame = Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(geometry),
                pixels,
                sha256: sha256.clone(),
            };
            let image =
                ImageBuffer::new(&[red, 0x22, 0x44, 0xff].repeat(words), width, height).unwrap();
            let reply = if sequence == 0 {
                Reply::Frame(frame, image)
            } else {
                Reply::PreviewDowngraded {
                    frame: Some((frame, image)),
                    resize_allowed: true,
                    verified_resize: false,
                    recording: None,
                }
            };
            app.pending = Some(0);
            app.apply_completion(
                &mut cx,
                Completion {
                    slot: 0,
                    result: Ok(reply),
                    failure: None,
                },
            );

            let cpu_bytes = cx.memory_report().texture_cpu_bytes - context_bytes;
            println!(
                "same_size_update={sequence} texture_cpu_bytes={cpu_bytes} expected_live_bytes={}",
                words * 8
            );
            assert_eq!(cpu_bytes, words * 8);
            let texture = app.tabs[0].texture.as_ref().unwrap();
            assert_eq!(texture.texture_id(), selected_id);
            let expected = 0xff002244 | (u32::from(red) << 16);
            assert!(matches!(
                texture.get_format(&mut cx),
                TextureFormat::VecBGRAu8_32 { width: w, height: h, data: Some(data),
                    updated: TextureUpdated::Partial(dirty) }
                    if *w == width && *h == height && data.len() == words
                        && data.iter().all(|pixel| *pixel == expected)
                        && dirty.origin.x == 0 && dirty.origin.y == 0
                        && dirty.size.width == width && dirty.size.height == height
            ));
            assert_eq!(app.displayed, Some((0, sha256)));
            assert_eq!(app.tabs[0].frame_revision, 2 + sequence as u64);
            let neighbor = app.tabs[1].texture.as_ref().unwrap();
            assert_eq!(neighbor.texture_id(), neighbor_id);
            assert!(matches!(neighbor.get_format(&mut cx),
                TextureFormat::VecBGRAu8_32 { data: Some(data), updated: TextureUpdated::Empty, .. }
                    if data.len() == words && data.iter().all(|pixel| *pixel == 0xff040506)));
            assert_eq!(app.tabs[1].frame_revision, neighbor_revision);
        }
    }

    #[test]
    fn repeated_frame_digest_keeps_the_displayed_texture_through_mapping_change() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let pixels = [128, 96];
        let (width, height) = (pixels[0] as usize, pixels[1] as usize);
        let words = width * height;
        let geometry = ResizeGeometry {
            requested: pixels,
            layout: [128.0, 96.0],
            dpi: 1.0,
        };
        let updated_geometry = ResizeGeometry {
            requested: [64, 48],
            layout: [64.0, 48.0],
            dpi: 2.0,
        };
        let frame = |geometry, sequence, digest: &str| Frame {
            sequence: FrameSequence::Observed(sequence),
            resize: Some(geometry),
            pixels,
            sha256: digest.into(),
        };
        for mipmapped in [false, true] {
            let data = Some(vec![0xff112244; words]);
            let format = if mipmapped {
                TextureFormat::VecMipBGRAu8_32 {
                    width,
                    height,
                    data,
                    max_level: Some(0),
                    wrap: TextureWrap::ClampToEdge,
                    updated: TextureUpdated::Full,
                }
            } else {
                TextureFormat::VecBGRAu8_32 {
                    width,
                    height,
                    data,
                    updated: TextureUpdated::Full,
                }
            };
            let already_displayed = Texture::new_with_format(&mut cx, format);
            app.tabs[0].texture = Some(already_displayed.clone());
            app.tabs[0].session = Some(remote_client::owned_session_fixture());
            app.tabs[0].replace_frame(frame(geometry, 9, "repeated"));
            app.viewport = Some(pixels);
            app.show_selected(&mut cx);
            assert_eq!(app.displayed, Some((0, "repeated".into())));
            let mut neighbor = remote_client::owned_session_fixture();
            neighbor.id = "app_00000000000000000000000000000002".into();
            app.tabs[1].session = Some(neighbor);
            app.tabs[1].texture = Some(Texture::new_with_format(
                &mut cx,
                TextureFormat::VecBGRAu8_32 {
                    width,
                    height,
                    data: Some(vec![0xffeeddcc; words]),
                    updated: TextureUpdated::Empty,
                },
            ));
            app.tabs[1].replace_frame(frame(geometry, 4, "neighbor"));
            let revision = app.tabs[0].frame_revision;
            let neighbor_id = app.tabs[1].texture.as_ref().unwrap().texture_id();
            let before = cx.memory_report().texture_cpu_bytes;

            app.pending = Some(0);
            app.viewport = Some(updated_geometry.requested);
            app.apply_completion(
                &mut cx,
                Completion {
                    slot: 0,
                    result: Ok(Reply::Frame(
                        frame(updated_geometry, 12, "repeated"),
                        ImageBuffer::new(&[0x11, 0x22, 0x44, 0xff].repeat(words), width, height)
                            .unwrap(),
                    )),
                    failure: None,
                },
            );

            let after = cx.memory_report().texture_cpu_bytes;
            println!("repeat_full_mip={mipmapped} cpu_before={before} cpu_after={after}");
            assert_eq!(
                after, before,
                "same verified pixels retained a second CPU buffer"
            );
            assert_eq!(
                app.tabs[0].texture.as_ref().unwrap().texture_id(),
                already_displayed.texture_id()
            );
            assert_eq!(app.tabs[0].frame_revision, revision + 1);
            let updated = app.tabs[0].frame.as_ref().unwrap();
            assert_eq!(updated.sequence, FrameSequence::Observed(12));
            assert_eq!(updated.resize.unwrap().layout, updated_geometry.layout);
            assert_eq!(
                app.tabs[1].texture.as_ref().unwrap().texture_id(),
                neighbor_id
            );
            assert_eq!(
                app.tabs[1].frame.as_ref().unwrap().sequence,
                FrameSequence::Observed(4)
            );
            assert_eq!(app.displayed, Some((0, "repeated".into())));
        }
    }

    #[test]
    fn preview_texture_replaces_incompatible_or_full_update_textures() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        for prior in ["mip", "placeholder", "different size", "full update"] {
            let placeholder = cx.null_texture();
            let texture = match prior {
                "mip" => Texture::new_with_format(
                    &mut cx,
                    TextureFormat::VecMipBGRAu8_32 {
                        width: 4,
                        height: 4,
                        data: Some(vec![0; 16]),
                        max_level: Some(0),
                        wrap: TextureWrap::ClampToEdge,
                        updated: TextureUpdated::Empty,
                    },
                ),
                "placeholder" => placeholder.clone(),
                "full update" => Texture::new_with_format(
                    &mut cx,
                    TextureFormat::VecBGRAu8_32 {
                        width: 4,
                        height: 4,
                        data: Some(vec![0; 16]),
                        updated: TextureUpdated::Full,
                    },
                ),
                _ => Texture::new_with_format(
                    &mut cx,
                    TextureFormat::VecBGRAu8_32 {
                        width: 8,
                        height: 8,
                        data: Some(vec![0; 64]),
                        updated: TextureUpdated::Empty,
                    },
                ),
            };
            let prior_id = texture.texture_id();
            let mut tab = Tab {
                texture: Some(texture),
                ..Tab::default()
            };
            tab.install_frame(
                &mut cx,
                Frame {
                    sequence: FrameSequence::Legacy,
                    resize: None,
                    pixels: [4, 4],
                    sha256: "replacement".into(),
                },
                ImageBuffer::new(&[0xff, 0, 0, 0xff].repeat(16), 4, 4).unwrap(),
            );
            let new_texture = tab.texture.as_ref().unwrap();
            assert_ne!(new_texture.texture_id(), prior_id, "{prior}");
            assert_eq!(
                matches!(
                    new_texture.get_format(&mut cx),
                    TextureFormat::VecMipBGRAu8_32 { .. }
                ),
                image_cache_use_mipmaps(),
            );
            assert!(matches!(
                new_texture.get_format(&mut cx),
                TextureFormat::VecBGRAu8_32 { width, height, data: Some(data), .. }
                | TextureFormat::VecMipBGRAu8_32 { width, height, data: Some(data), .. }
                    if (*width, *height) == (4, 4) && data.len() >= 16
                        && data[..16].iter().all(|pixel| *pixel == 0xffff0000)
            ));
            assert!(matches!(
                placeholder.get_format(&mut cx),
                TextureFormat::VecBGRAu8_32 { data: Some(data), .. }
                    if data.iter().all(|pixel| *pixel == 0)
            ));
            assert_eq!(tab.frame_revision, 1);
            assert_eq!(tab.frame.as_ref().unwrap().sha256, "replacement");
        }
    }

    fn refuse_worker_start() -> std::io::Result<Worker> {
        Err(std::io::Error::other("injected thread creation failure"))
    }

    #[test]
    fn worker_start_refusal_reports_undispatched_launch_without_requeue() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let neighbor = remote_client::owned_session_fixture();
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[1].frame = Some(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: [1, 1],
            sha256: "neighbor-frame".into(),
        });

        app.queue_with_worker(
            &mut cx,
            0,
            Job::Launch(tab_profile(0).unwrap()),
            refuse_worker_start,
        );

        assert_eq!(
            app.tabs[0].error.as_deref(),
            Some(
                "MSS · NOT_DISPATCHED · Desktop worker could not start: injected thread creation failure"
            )
        );
        assert!(app.tabs[0].session.is_none());
        assert!(app.tabs[0].unresolved_outcome.is_none());
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
        assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor-frame");
        app.drive_selected(&mut cx);
        assert!(app.worker.is_none() && app.pending.is_none());
        assert_eq!(app.pending_timer.0, Timer::default().0);
    }

    #[test]
    fn worker_start_refusal_releases_recording_without_losing_handoff() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let directory = std::path::PathBuf::from("reviewed-worker-start-fixture");
        let tab = &mut app.tabs[1];
        tab.prepared_handoff = Some(HandoffPackage {
            directory: directory.clone(),
            manifest: String::new(),
            description: String::new(),
            actions: String::new(),
            files: Vec::new(),
        });
        tab.handoff_result = Some(codex_handoff::Delivery {
            directory: directory.clone(),
            status: "OUTCOME_UNKNOWN",
            message: "fixture prior delivery receipt".into(),
        });
        tab.request_recording(RecordingCommand::Start);
        let command = tab.record_request.take().unwrap();

        app.queue_with_worker(
            &mut cx,
            1,
            Job::Recording {
                session: None,
                command,
            },
            refuse_worker_start,
        );

        let tab = &app.tabs[1];
        assert!(!tab.record_busy && tab.record_request.is_none());
        assert!(matches!(
            &tab.recording_issue,
            Some(RecordingIssue::Error(message)) if message.contains("NOT_DISPATCHED")
        ));
        assert_eq!(tab.prepared_handoff.as_ref().unwrap().directory, directory);
        assert_eq!(
            tab.handoff_result.as_ref().unwrap().status,
            "OUTCOME_UNKNOWN"
        );
        assert!(app.tabs[0].error.is_none());
        assert!(app.worker.is_none() && app.pending.is_none());
        assert_eq!(app.pending_timer.0, Timer::default().0);
    }

    #[test]
    fn worker_start_refusal_path_does_not_start_replacement_for_cleanup_check() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let session = remote_client::owned_session_fixture();
        let unknown = "MSS · OUTCOME_UNKNOWN · owner close was not confirmed";
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].owner_close_recovery = Some(OwnerCloseRecovery::Checking);
        app.tabs[0].unresolved_outcome = Some(unknown.into());

        app.queue_with_worker(&mut cx, 0, Job::RecheckOwnedClose(session.clone()), || {
            panic!("cleanup check must retain its original connection")
        });

        assert!(app.worker.is_none() && app.pending.is_none());
        assert_eq!(app.pending_timer.0, Timer::default().0);
        assert!(app.tabs[0].session.as_ref() == Some(&session));
        assert!(app.tabs[0].owner_close_recovery == Some(OwnerCloseRecovery::Unverified));
        assert_eq!(app.tabs[0].unresolved_outcome.as_deref(), Some(unknown));
    }

    #[test]
    fn recording_start_refusal_keeps_existing_package_and_delivery() {
        let directory = std::path::PathBuf::from("reviewed-fixture-package");
        let mut tab = Tab {
            prepared_handoff: Some(HandoffPackage {
                directory: directory.clone(),
                manifest: String::new(),
                description: String::new(),
                actions: String::new(),
                files: Vec::new(),
            }),
            handoff_result: Some(codex_handoff::Delivery {
                directory: directory.clone(),
                status: "OUTCOME_UNKNOWN",
                message: "fixture delivery receipt".into(),
            }),
            ..Tab::default()
        };
        let mut worker = Worker::start().expect("start empty worker");
        worker.stop();
        tab.request_recording(RecordingCommand::Start);
        let command = tab.record_request.take().unwrap();
        let accepted = tab.submit_job(
            &worker,
            0,
            Job::Recording {
                session: Some(remote_client::owned_session_fixture()),
                command,
            },
        );
        assert!(worker.finish().is_ok());
        assert_eq!(accepted, Err(WorkerSubmitError::Closed));
        assert!(!tab.record_busy);
        assert_eq!(
            tab.prepared_handoff
                .as_ref()
                .map(|package| &package.directory),
            Some(&directory)
        );
        assert_eq!(
            tab.handoff_result.as_ref().unwrap().status,
            "OUTCOME_UNKNOWN"
        );
        let started = tab.accept_recording_status(RecordingStatus {
            active: true,
            directory: Some(directory.join("new")),
            recording_directory: Some(directory.join("new")),
            message: "Recording".into(),
        });
        assert!(started);
        assert!(tab.prepared_handoff.is_none());
        assert!(tab.handoff_result.is_none());
    }

    #[test]
    fn recording_queue_rejection_releases_wait_and_preserves_review_paths() {
        let mut worker = Worker::start().expect("start empty worker");
        worker.stop();
        let directory = std::path::PathBuf::from("fixture-recording");
        let mut tab = Tab {
            record_busy: true,
            recording: Some(RecordingStatus {
                active: true,
                directory: Some(directory.clone()),
                recording_directory: Some(directory.clone()),
                message: "Recording".into(),
            }),
            ..Tab::default()
        };
        let submitted = tab.submit_job(
            &worker,
            0,
            Job::Recording {
                session: Some(remote_client::owned_session_fixture()),
                command: RecordingCommand::Stop,
            },
        );
        assert!(
            worker.finish().is_ok(),
            "the empty stopped worker never starts a Peer"
        );
        assert_eq!(submitted, Err(WorkerSubmitError::Closed));
        assert!(
            !tab.record_busy,
            "no completion will follow a rejected submission"
        );
        assert!(!tab.recording_active());
        assert!(tab.recording_unverified());
        let status = tab.recording.as_ref().unwrap();
        assert!(status.active);
        assert_eq!(status.directory.as_ref(), Some(&directory));
        assert_eq!(status.recording_directory.as_ref(), Some(&directory));
        assert_eq!(status.message, "Recording");
        assert!(
            tab.recording_issue
                .as_ref()
                .unwrap()
                .message()
                .contains("NOT_DISPATCHED")
        );
    }

    #[test]
    fn recording_worker_loss_does_not_keep_a_live_recording_claim() {
        let directory = std::path::PathBuf::from("fixture-recording");
        let mut tabs = [
            Tab {
                session: Some(remote_client::owned_session_fixture()),
                recording: Some(RecordingStatus {
                    active: true,
                    directory: Some(directory.clone()),
                    recording_directory: Some(directory.clone()),
                    message: "Recording".into(),
                }),
                record_busy: true,
                record_request: Some(RecordingCommand::Stop),
                ..Tab::default()
            },
            Tab {
                record_busy: true,
                record_request: Some(RecordingCommand::Screenshot),
                ..Tab::default()
            },
            Tab {
                record_busy: true,
                ..Tab::default()
            },
            Tab::default(),
        ];
        invalidate_worker_tabs(&mut tabs, Some(2), "MSS · TRANSPORT_LOST");
        assert!(!tabs[0].recording_active());
        let last_known = tabs[0].recording.as_ref().unwrap();
        assert!(last_known.active);
        assert_eq!(last_known.recording_directory.as_ref(), Some(&directory));
        assert!(tabs[0].recording_unverified());
        assert!(
            tabs[0]
                .recording_issue
                .as_ref()
                .unwrap()
                .message()
                .contains("NOT_DISPATCHED")
        );
        assert_eq!(last_known.message, "Recording");
        assert!(!tabs[1].record_busy && tabs[1].record_request.is_none());
        assert!(
            tabs[1]
                .recording_issue
                .as_ref()
                .unwrap()
                .message()
                .contains("NOT_DISPATCHED")
        );
        assert!(!tabs[2].record_busy && tabs[2].recording_unverified());
        assert!(tabs[2].recording.is_none());
        assert!(tabs[3].recording_issue.is_none());
    }

    #[test]
    fn desktop_close_timeout_reports_only_unconfirmed_recording_work() {
        let status = |active| RecordingStatus {
            active,
            directory: None,
            recording_directory: None,
            message: "prior receipt".into(),
        };
        let mut tabs = [
            Tab {
                recording: Some(status(true)),
                record_busy: true,
                record_request: Some(RecordingCommand::Stop),
                ..Tab::default()
            },
            Tab {
                // The worker accepted an operation, but no reply reached the UI.
                recording: Some(status(false)),
                record_busy: true,
                ..Tab::default()
            },
            Tab {
                recording: Some(status(false)),
                ..Tab::default()
            },
            Tab {
                record_request: Some(RecordingCommand::Start),
                record_busy: true,
                ..Tab::default()
            },
        ];
        invalidate_worker_tabs(&mut tabs, Some(1), "MSS · Closing Desktop");

        assert_eq!(
            desktop_close_timeout_message(&tabs),
            concat!(
                "MSS · CLEANUP_PENDING · Desktop worker exit was not confirmed",
                " · RECORDING_FINALIZATION_UNVERIFIED (RudraOffice A)",
                " · RECORDING_COMPLETION_UNVERIFIED (RudraOffice B)"
            )
        );
        assert!(tabs[0].recording.as_ref().unwrap().active);
        assert!(!tabs[0].recording_active());
        assert!(!tabs[2].recording_unverified());
        assert!(matches!(
            &tabs[3].recording_issue,
            Some(RecordingIssue::Error(message)) if message.contains("NOT_DISPATCHED")
        ));
        let idle = [Tab::default()];
        assert_eq!(
            desktop_close_timeout_message(&idle),
            "MSS · CLEANUP_PENDING · Desktop worker exit was not confirmed"
        );
    }

    #[test]
    fn worker_loss_keeps_prior_tab_outcomes_and_blocks_refresh() {
        let size = [800, 600];
        let transport = "MSS · TRANSPORT_LOST · Desktop worker stopped";
        let mut tabs = [
            Tab {
                session: Some(remote_client::owned_session_fixture()),
                frame: Some(Frame {
                    sequence: FrameSequence::Legacy,
                    resize: None,
                    pixels: size,
                    sha256: "fixture".into(),
                }),
                ..Tab::default()
            },
            Tab {
                session: Some(remote_client::owned_session_fixture()),
                ..Tab::default()
            },
        ];
        tabs[0].set_session_error("MSS · OUTCOME_UNKNOWN · resize reply not confirmed".into());
        tabs[1].set_input_error(Some("MSS · OUTCOME_UNKNOWN".into()));
        tabs[1].set_input_error(Some("Input queue full".into()));
        tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: size,
            sha256: "fixture".into(),
        });
        tabs[1].preview_recovery = Some(PreviewRecovery::CaptureUnavailable {
            previous_resize: None,
            requested: true,
        });
        invalidate_worker_tabs(&mut tabs, Some(1), transport);

        assert_eq!(
            tabs[0].error_status("waiting".into()),
            format!("{transport} · MSS · OUTCOME_UNKNOWN · resize reply not confirmed")
        );
        assert_eq!(
            tabs[1].error_status("waiting".into()),
            format!("{transport} · MSS · OUTCOME_UNKNOWN")
        );
        for tab in &mut tabs {
            assert!(tab.frame.is_none());
            tab.request_preview_recovery();
            assert!(refresh_job(tab, size).is_none());
        }
    }

    #[test]
    fn worker_unknown_is_attributed_only_to_the_matching_tab() {
        let unknown = "MSS · OUTCOME_UNKNOWN · close response was lost";
        let transport = "MSS · TRANSPORT_LOST · Desktop worker stopped";
        let mut tabs = [
            Tab {
                session: Some(remote_client::owned_session_fixture()),
                ..Tab::default()
            },
            Tab::default(),
            Tab::default(),
        ];
        tabs[0].set_input_error(Some("Diagnostic refers to OUTCOME_UNKNOWN".into()));
        invalidate_worker_tabs(&mut tabs, Some(1), unknown);
        assert_eq!(
            tabs[0].error_status("waiting".into()),
            "MSS · TRANSPORT_LOST · Desktop worker unavailable"
        );
        assert_eq!(tabs[1].error_status("waiting".into()), unknown);
        assert!(tabs[2].error.is_none());

        invalidate_worker_tabs(&mut tabs, None, transport);
        assert_eq!(
            tabs[1].error_status("waiting".into()),
            format!("{transport} · {unknown}")
        );
        invalidate_worker_tabs(&mut tabs, None, transport);
        assert_eq!(
            tabs[1].error_status("waiting".into()),
            format!("{transport} · {unknown}")
        );
    }

    #[test]
    fn pending_timeout_uses_ready_correlated_completion_before_invalidating_tabs() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        for reply_slot in [Some(0), Some(1), None] {
            let mut app = app_without_worker();
            let session = remote_client::owned_session_fixture();
            let mut neighbor = session.clone();
            neighbor.id = "app_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into();
            app.tabs[0].session = Some(session.clone());
            app.tabs[1].session = Some(neighbor.clone());
            app.tabs[1].frame = Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: None,
                pixels: [1, 1],
                sha256: "neighbor-frame".into(),
            });
            app.pending = Some(0);
            let reply = reply_slot.map(|slot| Completion {
                slot,
                result: Ok(Reply::Disconnected {
                    recording: None,
                    error: None,
                }),
                failure: None,
            });
            app.handle_pending_timeout(&mut cx, reply);

            assert!(app.pending.is_none());
            assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
            if reply_slot == Some(0) {
                assert!(
                    app.tabs[0].session.is_none(),
                    "the close was already confirmed"
                );
                assert!(app.tabs[0].error.is_none());
                assert!(!app.tabs[0].has_unresolved_outcome());
                assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor-frame");
                assert!(app.tabs[1].error.is_none());
            } else {
                assert!(app.tabs[0].session.as_ref() == Some(&session));
                assert!(app.tabs[0].has_unresolved_outcome());
                assert!(!app.tabs[1].has_unresolved_outcome());
                assert!(
                    app.tabs[1]
                        .error
                        .as_deref()
                        .is_some_and(|e| e.contains("TRANSPORT_LOST"))
                );
            }
        }
    }

    #[test]
    fn stopped_worker_rejects_preview_and_retires_its_cached_frame() {
        let mut worker = Worker::start().expect("start empty worker");
        worker.stop();
        let session = remote_client::owned_session_fixture();
        let mut tab = Tab {
            session: Some(session.clone()),
            frame: Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: None,
                pixels: [800, 600],
                sha256: "historical-frame".into(),
            }),
            ..Tab::default()
        };

        let submitted = tab.submit_job(
            &worker,
            0,
            Job::Preview {
                session,
                previous_sha256: Some("historical-frame".into()),
                previous_resize: None,
            },
        );

        assert!(worker.finish().is_ok());
        assert_eq!(submitted, Err(WorkerSubmitError::Closed));
        assert!(
            tab.frame.is_none(),
            "no later completion can retire the old frame"
        );
        assert!(
            tab.error
                .as_deref()
                .is_some_and(|error| error.contains("TRANSPORT_LOST"))
        );
        assert!(tab.session.is_some());
        assert!(refresh_job(&mut tab, [800, 600]).is_none());
    }

    #[test]
    fn unchanged_displayed_preview_advances_freshness_without_redraw() {
        use std::{cell::Cell, rc::Rc};

        struct RedrawProbe(Rc<Cell<u32>>);
        impl ScriptApply for RedrawProbe {}
        impl WidgetNode for RedrawProbe {
            fn widget_uid(&self) -> WidgetUid {
                WidgetUid(1)
            }

            fn walk(&mut self, _cx: &mut Cx) -> Walk {
                Walk::default()
            }

            fn area(&self) -> Area {
                Area::Empty
            }

            fn redraw(&mut self, _cx: &mut Cx) {
                self.0.set(self.0.get() + 1);
            }
        }
        impl Widget for RedrawProbe {}

        let mut cx = Cx::new(Box::new(|_, _| {}));
        let redraws = Rc::new(Cell::new(0));
        let size = [800, 600];
        let mut app = App {
            ui: WidgetRef::new_with_inner(Box::new(RedrawProbe(Rc::clone(&redraws)))),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: None,
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: Some(size),
            debounce: Timer::default(),
            displayed: Some((0, "frame".into())),
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        };
        let tab = &mut app.tabs[0];
        tab.session = Some(remote_client::owned_session_fixture());
        tab.texture = Some(Texture::new(&mut cx));
        tab.replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested: size,
                layout: [800.0, 600.0],
                dpi: 1.0,
            }),
            pixels: size,
            sha256: "frame".into(),
        });
        let revision = tab.frame_revision;
        let observed = Instant::now() - Duration::from_secs(1);
        tab.preview_observed_at = Some(observed);
        let timer = app.debounce.0;
        app.pending = Some(0);

        let preview = |slot, sha256: &str, sequence| Completion {
            slot,
            result: Ok(Reply::PreviewUnchanged {
                sha256: sha256.into(),
                sequence,
            }),
            failure: None,
        };
        let unchanged = |slot| preview(slot, "frame", FrameSequence::Legacy);
        app.apply_completion(&mut cx, unchanged(0));
        assert!(app.tabs[0].preview_observed_at.unwrap() > observed);
        assert_eq!(app.tabs[0].frame_revision, revision);
        assert_eq!(app.pending, None);
        assert_ne!(app.debounce.0, timer);
        assert_eq!(redraws.get(), 0, "matching displayed frame was repainted");

        app.pending = Some(0);
        app.apply_completion(&mut cx, preview(0, "other", FrameSequence::Observed(9)));
        assert_eq!(app.tabs[0].frame_revision, revision);
        assert_eq!(redraws.get(), 0);

        let view = app.displayed_input_view().unwrap();
        app.human_inputs.push_back((
            view.clone(),
            Input::Click {
                point: dvec2(20.0, 10.0),
                button: 0,
                modifiers: KeyModifiers::default(),
            },
        ));
        app.press = Some(Press {
            view: view.clone(),
            point: dvec2(20.0, 10.0),
            button: 0,
            modifiers: KeyModifiers::default(),
        });
        app.pending = Some(0);
        app.apply_completion(&mut cx, preview(0, "frame", FrameSequence::Observed(9)));
        assert_eq!(redraws.get(), 1);
        assert!(app.press.is_none() && app.human_inputs.is_empty());
        let replacement = app.displayed_input_view().unwrap();
        assert_eq!(replacement.frame_sequence, FrameSequence::Observed(9));
        assert!(replacement.same_target(&view));
        assert_ne!(replacement.frame_revision, view.frame_revision);
        app.pending = Some(0);
        app.apply_completion(&mut cx, preview(0, "frame", FrameSequence::Observed(9)));
        assert_eq!(redraws.get(), 1);
        assert_eq!(app.tabs[0].frame_revision, replacement.frame_revision);

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::Input {
                    result: Err(remote_client::STALE_INPUT_FRAME.into()),
                    recording: None,
                }),
                failure: None,
            },
        );
        assert_eq!(
            app.tabs[0].frame.as_ref().unwrap().sequence,
            FrameSequence::Unverified
        );
        assert_eq!(
            app.tabs[0].input_error.as_deref(),
            Some(remote_client::STALE_INPUT_FRAME)
        );
        assert!(matches!(
            refresh_job(&mut app.tabs[0], size),
            Some(Job::Preview { .. })
        ));
        assert!(!app.tabs[0].has_unresolved_outcome());

        app.pending = Some(0);
        app.apply_completion(&mut cx, preview(0, "frame", FrameSequence::Observed(10)));
        assert!(app.tabs[0].input_error.is_none());
        app.pending = Some(0);
        app.apply_completion(&mut cx, preview(0, "frame", FrameSequence::Unverified));
        assert_eq!(
            app.tabs[0].frame.as_ref().unwrap().sequence,
            FrameSequence::Unverified
        );
        assert!(
            !app.displayed_input_view()
                .unwrap()
                .frame_sequence
                .allows_pointer()
        );
        redraws.set(0);
        let unchanged = |slot| preview(slot, "frame", FrameSequence::Unverified);

        app.tabs[2].remember_attachment_cleanup("app_neighbor".into(), None, None);
        app.tabs[2].request_detach(false);
        assert!(app.tabs[2].detach_requested);
        app.pending = Some(0);
        app.apply_completion(&mut cx, unchanged(0));
        assert!(!app.tabs[2].detach_requested);
        assert!(
            app.tabs[2]
                .error
                .as_deref()
                .unwrap()
                .contains("Original connection is unavailable")
        );
        assert_eq!(redraws.get(), 0, "neighbor cleanup painted selected tab");

        app.displayed = None;
        app.pending = Some(0);
        app.apply_completion(&mut cx, unchanged(0));
        assert_eq!(redraws.get(), 1, "an undisplayed frame still needs paint");

        app.tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Unverified,
            resize: None,
            pixels: size,
            sha256: "frame".into(),
        });
        app.pending = Some(1);
        app.apply_completion(&mut cx, unchanged(1));
        assert!(app.tabs[1].preview_observed_at.is_some());
        assert_eq!(
            redraws.get(),
            1,
            "reply for inactive tab painted selected tab"
        );

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewDowngraded {
                    frame: None,
                    resize_allowed: true,
                    verified_resize: false,
                    recording: None,
                }),
                failure: None,
            },
        );
        assert_eq!(redraws.get(), 2, "permission downgrade still needs paint");
        assert!(!app.tabs[0].session.as_ref().unwrap().input_allowed);
        assert_eq!(app.tabs[0].frame.as_ref().unwrap().sha256, "frame");

        let observed = app.tabs[0].preview_observed_at;
        app.pending = Some(0);
        app.apply_completion(&mut cx, unchanged(1));
        assert_eq!(app.tabs[0].preview_observed_at, observed);
        assert!(
            app.tabs[0]
                .error
                .as_deref()
                .unwrap()
                .contains("did not match")
        );
        assert_eq!(redraws.get(), 3, "mismatched slot still needs paint");
    }

    #[test]
    fn displayed_pointer_view_changes_when_frame_is_replaced_at_same_size() {
        let size = [800, 600];
        let mut app = App {
            ui: WidgetRef::default(),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: None,
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: Some(size),
            debounce: Timer::default(),
            displayed: None,
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        };
        app.tabs[0].session = Some(remote_client::owned_session_fixture());
        let set_frame = |app: &mut App, hash: &str| {
            app.tabs[0].replace_frame(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested: size,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: size,
                sha256: hash.into(),
            });
            app.displayed = Some((0, hash.into()));
        };

        set_frame(&mut app, "first");
        let pressed = app.displayed_input_view().unwrap();
        let same = app.displayed_input_view().unwrap();
        assert!(pressed == same, "ordinary redraw of the same frame");
        set_frame(&mut app, "second");
        let newer = app.displayed_input_view().unwrap();
        assert!(
            pressed != newer,
            "stale gesture survived a frame replacement"
        );
        assert!(
            pressed.same_target(&newer),
            "text retains its stable target"
        );
        let bounds = Rect {
            pos: dvec2(0.0, 0.0),
            size: dvec2(800.0, 600.0),
        };
        let projection = |view: InputView| DrawnInput {
            view,
            area: Area::Empty,
            rect: bounds,
            clip: bounds,
        };
        let drawn = projection(pressed.clone());
        assert!(drawn.matches(&same, bounds, bounds));
        assert!(!drawn.matches(&newer, bounds, bounds));
        assert!(!drawn.matches(&same, bounds.translate(dvec2(1.0, 0.0)), bounds));
        assert!(!drawn.matches(&same, bounds, bounds.translate(dvec2(1.0, 0.0))));
        app.set_drawn_input(Some(drawn));
        app.press = Some(Press {
            view: pressed.clone(),
            point: dvec2(20.0, 10.0),
            button: 0,
            modifiers: KeyModifiers::default(),
        });
        app.human_inputs.push_back((
            pressed.clone(),
            Input::Click {
                point: dvec2(20.0, 10.0),
                button: 0,
                modifiers: KeyModifiers::default(),
            },
        ));
        app.human_inputs
            .push_back((pressed.clone(), Input::Text("fixture".into())));
        app.set_drawn_input(Some(projection(same)));
        assert!(app.press.is_some());
        assert_eq!(app.human_inputs.len(), 2);
        app.set_drawn_input(Some(projection(newer)));
        assert!(app.press.is_none());
        assert!(
            matches!(app.human_inputs.pop_front(), Some((_, Input::Text(text))) if text == "fixture")
        );
        assert!(app.human_inputs.is_empty());
        set_frame(&mut app, "first");
        let returned = app.displayed_input_view().unwrap();
        assert!(
            pressed != returned,
            "a later frame reused the press binding"
        );
    }

    #[test]
    fn passive_preview_timer_survives_reselection_and_background_replies() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let size = [800, 600];
        app.viewport = Some(size);
        let mut observer = remote_client::owned_session_fixture();
        observer.owner = false;
        observer.resize_allowed = false;
        observer.input_allowed = false;
        app.tabs[0].session = Some(observer);
        app.tabs[0].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Legacy,
                resize: None,
                pixels: [1, 1],
                sha256: "passive".into(),
            },
            ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
        );
        let observed = Instant::now() - Duration::from_secs(1);
        app.tabs[0].preview_observed_at = Some(observed);
        app.select(&mut cx, 1);
        app.select(&mut cx, 0);
        assert!(app.tabs[0].resync);
        let armed = app.debounce.0;
        assert_ne!(armed, 0);

        let discovery = || Completion {
            slot: 1,
            result: Ok(Reply::Discovered(vec![])),
            failure: None,
        };
        for _ in 0..3 {
            app.pending = Some(1);
            app.apply_completion(&mut cx, discovery());
            app.select(&mut cx, 0);
            assert_eq!(app.debounce.0, armed, "read-only refresh was postponed");
        }

        app.pending = Some(1);
        app.handle_event(
            &mut cx,
            &Event::Timer(TimerEvent {
                time: None,
                timer_id: armed,
            }),
        );
        assert_eq!(app.debounce.0, 0);
        app.apply_completion(&mut cx, discovery());
        let rearmed = app.debounce.0;
        assert_ne!(rearmed, 0);
        assert_ne!(rearmed, armed);
        assert_eq!(app.stable_preview_observation(), Some(observed));
        assert!(matches!(
            refresh_job(&mut app.tabs[0], size),
            Some(Job::Preview { session, previous_sha256: Some(digest), previous_resize: None })
                if !session.resize_allowed && digest == "passive"
        ));

        let unchanged = |sha256: &str| Completion {
            slot: 0,
            result: Ok(Reply::PreviewUnchanged {
                sha256: sha256.into(),
                sequence: FrameSequence::Legacy,
            }),
            failure: None,
        };
        app.pending = Some(0);
        app.apply_completion(&mut cx, unchanged("other digest"));
        assert_eq!(app.debounce.0, rearmed);
        assert_eq!(app.stable_preview_observation(), Some(observed));

        app.pending = Some(0);
        app.apply_completion(&mut cx, unchanged("passive"));
        assert_ne!(app.debounce.0, rearmed);
        assert!(app.stable_preview_observation().unwrap() > observed);

        app.tabs[0].session.as_mut().unwrap().resize_allowed = true;
        assert!(app.stable_preview_observation().is_none());
    }

    #[test]
    fn passive_preview_timer_survives_automatic_resize_fences() {
        let size = [800, 600];
        let next_size = [801, 600];
        let unknown = "MSS · OUTCOME_UNKNOWN · fixture resize reply was lost";
        for (storage_refused, outcome_unknown) in [(true, false), (false, true)] {
            let mut cx = Cx::new(Box::new(|_, _| {}));
            let mut app = app_without_worker();
            let session = remote_client::owned_session_fixture();
            assert!(session.resize_allowed);
            app.viewport = Some(size);
            app.tabs[0].session = Some(session.clone());
            app.tabs[0].resize_storage_refusal =
                storage_refused.then_some((size, "STORAGE_PRESSURE"));
            if outcome_unknown {
                app.tabs[0].remember_unresolved_outcome(unknown);
            }
            app.tabs[0].install_frame(
                &mut cx,
                Frame {
                    sequence: FrameSequence::Legacy,
                    resize: None,
                    pixels: [1, 1],
                    sha256: "passive-owned".into(),
                },
                ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
            );
            let observed = Instant::now() - Duration::from_secs(1);
            app.tabs[0].preview_observed_at = Some(observed);
            app.select(&mut cx, 1);
            app.select(&mut cx, 0);
            let armed = app.debounce.0;
            assert_ne!(armed, 0);
            assert!(app.tabs[0].resync);

            for _ in 0..3 {
                app.pending = Some(1);
                app.apply_completion(
                    &mut cx,
                    Completion {
                        slot: 1,
                        result: Ok(Reply::Discovered(vec![])),
                        failure: None,
                    },
                );
                app.select(&mut cx, 0);
                assert_eq!(app.debounce.0, armed, "owned passive refresh was postponed");
            }
            assert_eq!(app.stable_preview_observation(), Some(observed));
            assert!(app.displayed_input_view().is_none());
            assert!(matches!(
                refresh_job(&mut app.tabs[0], size),
                Some(Job::Preview { session: target, previous_resize: None, .. })
                    if target == session
            ));

            app.viewport = Some(next_size);
            app.schedule_refresh(&mut cx, None);
            assert_ne!(app.debounce.0, armed);
            let next = refresh_job(&mut app.tabs[0], next_size);
            if storage_refused {
                assert!(app.stable_preview_observation().is_none());
                assert!(matches!(
                    next, Some(Job::Resize { session: target, size })
                        if target == session && size == next_size
                ));
            } else {
                assert_eq!(app.stable_preview_observation(), Some(observed));
                assert!(matches!(
                    next, Some(Job::Preview { session: target, previous_resize: None, .. })
                        if target == session
                ));
            }
            assert_eq!(
                app.tabs[0].unresolved_outcome.as_deref(),
                outcome_unknown.then_some(unknown)
            );
            assert_eq!(
                app.tabs[0].resize_storage_refusal,
                storage_refused.then_some((size, "STORAGE_PRESSURE"))
            );
        }
    }

    #[test]
    fn unrelated_completions_do_not_postpone_a_stable_preview_timer() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let size = [800, 600];
        app.viewport = Some(size);
        app.tabs[0].session = Some(remote_client::owned_session_fixture());
        app.tabs[0].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested: size,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: [1, 1],
                sha256: "stable".into(),
            },
            ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
        );
        let observed = Instant::now() - Duration::from_secs(1);
        app.tabs[0].preview_observed_at = Some(observed);
        app.select(&mut cx, 0);
        let armed = app.debounce.0;
        assert_ne!(armed, 0);

        let discovery = || Completion {
            slot: 1,
            result: Ok(Reply::Discovered(vec![])),
            failure: None,
        };
        for _ in 0..3 {
            app.pending = Some(1);
            app.apply_completion(&mut cx, discovery());
            assert_eq!(
                app.debounce.0, armed,
                "unrelated completion postponed the timer"
            );
        }
        app.select(&mut cx, 0);
        assert_eq!(
            app.debounce.0, armed,
            "reselecting the same view postponed the timer"
        );

        app.pending = Some(1);
        app.handle_event(
            &mut cx,
            &Event::Timer(TimerEvent {
                time: None,
                timer_id: armed,
            }),
        );
        assert_eq!(app.pending, Some(1));
        assert_eq!(
            app.debounce.0, 0,
            "the one-shot must be consumed even if the worker is busy"
        );
        app.apply_completion(&mut cx, discovery());
        assert_ne!(app.debounce.0, 0);
        assert_ne!(app.debounce.0, armed);
        assert_eq!(app.tabs[0].preview_observed_at, Some(observed));

        let elapsed = Duration::from_millis(100);
        assert_eq!(
            stable_preview_wait(observed, observed + elapsed),
            LIVE_PREVIEW_INTERVAL - elapsed
        );
        assert_eq!(
            stable_preview_wait(observed, observed + LIVE_PREVIEW_INTERVAL),
            Duration::from_millis(1)
        );

        // A changed viewport must debounce normally even when the mapped frame is old.
        let old_timer = app.debounce.0;
        app.viewport = Some([801, 600]);
        app.schedule_refresh(&mut cx, Some(observed));
        assert_ne!(app.debounce.0, old_timer);
        assert!(app.stable_preview_observation().is_none());
    }

    #[test]
    fn overdue_preview_gets_one_turn_ahead_of_same_target_typing() {
        let size = [800, 600];
        let session = remote_client::owned_session_fixture();
        let resize = ResizeGeometry {
            requested: size,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let start = Instant::now();
        let due = start + LIVE_PREVIEW_INTERVAL;
        let mut tab = Tab {
            session: Some(session.clone()),
            frame: Some(Frame {
                sequence: FrameSequence::Unverified,
                resize: Some(resize),
                pixels: size,
                sha256: "typing-frame".into(),
            }),
            frame_revision: 10,
            preview_observed_at: Some(start),
            ..Tab::default()
        };
        let view = InputView {
            slot: 0,
            app_id: session.id.clone(),
            pid: session.pid,
            frame_revision: 1,
            frame_sequence: FrameSequence::Observed(8),
            geometry: InputGeometry {
                resize,
                pixels: size,
            },
        };
        let mut inputs = VecDeque::from([
            (
                view.clone(),
                Input::Key {
                    code: "Tab",
                    modifiers: KeyModifiers::default(),
                },
            ),
            (view.clone(), Input::Text("after tab".into())),
        ]);
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, start).is_none());
        assert!(matches!(
            due_preview_before_input(&mut tab, 0, size, &inputs, due),
            Some(Job::Preview { session: target, previous_sha256: Some(digest), previous_resize: Some((_, pixels)) })
                if target == session && digest == "typing-frame" && pixels == size
        ));
        assert!(matches!(
            inputs.front(),
            Some((_, Input::Key { code: "Tab", .. }))
        ));
        inputs.pop_front();
        assert!(matches!(inputs.front(), Some((_, Input::Text(text))) if text == "after tab"));

        tab.preview_observed_at = Some(due);
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, due).is_none());
        let later = due + LIVE_PREVIEW_INTERVAL;
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, later).is_some());
        assert!(due_preview_before_input(&mut tab, 1, size, &inputs, later).is_none());
        assert!(due_preview_before_input(&mut tab, 0, [801, 600], &inputs, later).is_none());

        let geometry = &mut inputs.front_mut().unwrap().0.geometry;
        geometry.resize.dpi = 2.0;
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, later).is_none());
        inputs.front_mut().unwrap().0 = view;
        tab.session.as_mut().unwrap().input_allowed = false;
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, later).is_none());
        tab.session.as_mut().unwrap().input_allowed = true;
        tab.resync = true;
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, later).is_none());
    }

    #[test]
    fn overdue_preview_gets_one_turn_ahead_of_a_recorded_hover() {
        let size = [800, 600];
        let session = remote_client::owned_session_fixture();
        let geometry = ResizeGeometry {
            requested: size,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let start = Instant::now();
        let mut tab = Tab {
            session: Some(session.clone()),
            frame: Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(geometry),
                pixels: size,
                sha256: "last-frame".into(),
            }),
            preview_observed_at: Some(start),
            recording: Some(RecordingStatus {
                active: true,
                message: String::new(),
                directory: None,
                recording_directory: None,
            }),
            ..Tab::default()
        };
        let view = InputView {
            slot: 0,
            app_id: session.id.clone(),
            pid: session.pid,
            frame_revision: tab.frame_revision,
            frame_sequence: FrameSequence::Legacy,
            geometry: InputGeometry {
                resize: geometry,
                pixels: size,
            },
        };
        let mut inputs = VecDeque::from([(
            view.clone(),
            Input::Move {
                point: dvec2(20.0, 20.0),
                modifiers: KeyModifiers::default(),
            },
        )]);
        for elapsed in [0, 75, 150, 225] {
            assert!(
                due_preview_before_input(
                    &mut tab,
                    0,
                    size,
                    &inputs,
                    start + Duration::from_millis(elapsed)
                )
                .is_none()
            );
        }
        let due = start + LIVE_PREVIEW_INTERVAL;
        assert!(matches!(
            due_preview_before_input(&mut tab, 0, size, &inputs, due),
            Some(Job::Preview { session: target, previous_sha256: Some(digest), previous_resize: Some((view, pixels)) })
                if target == session && digest == "last-frame" && view == geometry && pixels == size
        ));
        assert_eq!(inputs.len(), 1);

        inputs.push_back((view, Input::Text("explicit input".into())));
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, due).is_none());
        assert!(matches!(inputs.front(), Some((_, Input::Move { .. }))));
        assert!(matches!(inputs.back(), Some((_, Input::Text(_)))));
        inputs.pop_back();

        assert!(due_preview_before_input(&mut tab, 0, [801, 600], &inputs, due).is_none());
        assert!(due_preview_before_input(&mut tab, 1, size, &inputs, due).is_none());
        tab.resync = true;
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, due).is_none());
        tab.resync = false;

        tab.preview_recovery = Some(PreviewRecovery::CaptureUnavailable {
            previous_resize: Some((geometry, size)),
            requested: true,
        });
        tab.error = Some("capture unavailable".into());
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, due).is_none());
        assert!(matches!(
            tab.preview_recovery,
            Some(PreviewRecovery::CaptureUnavailable {
                requested: true,
                ..
            })
        ));
        tab.preview_recovery = None;
        tab.error = None;

        tab.preview_observed_at = Some(due);
        assert!(due_preview_before_input(&mut tab, 0, size, &inputs, due).is_none());
        assert!(
            due_preview_before_input(&mut tab, 0, size, &inputs, due + LIVE_PREVIEW_INTERVAL)
                .is_some()
        );
        assert_eq!(inputs.len(), 1);
    }

    #[test]
    fn stable_owned_refresh_reads_preview_without_resizing_again() {
        let size = [800, 600];
        let session = remote_client::owned_session_fixture();
        let geometry = remote_client::ResizeGeometry {
            requested: size,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let mut tab = Tab {
            session: Some(session),
            frame: Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(geometry),
                pixels: size,
                sha256: "fixture".into(),
            }),
            ..Tab::default()
        };
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Preview { previous_resize: Some((view, px)), .. })
                if view == geometry && px == size
        ));
        assert!(matches!(
            refresh_job(&mut tab, [801, 600]),
            Some(Job::Resize {
                size: [801, 600],
                ..
            })
        ));
        tab.resync = true;
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Resize { .. })
        ));
        tab.hidden = true;
        assert!(refresh_job(&mut tab, size).is_none());
    }

    #[test]
    fn input_completion_preserves_resize_intent_and_refreshes_a_stable_frame_read_only() {
        let size = [800, 600];
        let geometry = ResizeGeometry {
            requested: size,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let mut tab = Tab {
            session: Some(remote_client::owned_session_fixture()),
            frame: Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(geometry),
                pixels: size,
                sha256: "input-frame".into(),
            }),
            ..Tab::default()
        };
        let recording = RecordingStatus {
            active: true,
            message: "fixture recording".into(),
            directory: None,
            recording_directory: None,
        };
        assert!(!tab.complete_input(Ok(()), Some(recording)));
        assert!(tab.recording.as_ref().unwrap().active);
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Preview {
                previous_sha256: Some(digest),
                previous_resize: Some((view, pixels)),
                ..
            }) if digest == "input-frame" && view == geometry && pixels == size
        ));
        assert!(matches!(
            refresh_job(&mut tab, [801, 600]),
            Some(Job::Resize {
                size: [801, 600],
                ..
            })
        ));

        tab.resync = true;
        assert!(!tab.complete_input(Ok(()), None));
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Resize { .. })
        ));

        let unknown = "MSS · OUTCOME_UNKNOWN · input result was lost";
        assert!(tab.complete_input(Err(unknown.into()), None));
        assert_eq!(tab.input_error.as_deref(), Some(unknown));
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(unknown));
        assert!(tab.recording.as_ref().unwrap().active);
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Preview {
                previous_sha256: Some(digest),
                previous_resize: Some((view, pixels)),
                ..
            }) if digest == "input-frame" && view == geometry && pixels == size
        ));
        assert!(matches!(
            refresh_job(&mut tab, [801, 600]),
            Some(Job::Preview {
                previous_sha256: None,
                previous_resize: None,
                ..
            })
        ));
    }

    #[test]
    fn failed_read_only_preview_waits_for_explicit_selection_and_never_resizes() {
        let size = [800, 600];
        let geometry = remote_client::ResizeGeometry {
            requested: size,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let mut tab = Tab {
            session: Some(remote_client::owned_session_fixture()),
            error: Some("MSS · CAPTURE_UNVERIFIED".into()),
            preview_recovery: Some(PreviewRecovery::CaptureUnavailable {
                previous_resize: Some((geometry, size)),
                requested: false,
            }),
            ..Tab::default()
        };
        assert!(refresh_job(&mut tab, size).is_none());
        tab.request_preview_recovery();
        assert!(matches!(
            refresh_job(&mut tab, size),
            Some(Job::Preview { session, previous_sha256: None, previous_resize: Some((view, px)) })
                if session.pid == 42 && view == geometry && px == size
        ));
        assert!(
            refresh_job(&mut tab, size).is_none(),
            "selection is consumed"
        );
        tab.request_preview_recovery();
        tab.close_requested = true;
        assert!(refresh_job(&mut tab, [801, 600]).is_none());
        tab.close_requested = false;
        tab.detach_requested = true;
        assert!(refresh_job(&mut tab, [801, 600]).is_none());
        tab.detach_requested = false;
        assert!(matches!(
            refresh_job(&mut tab, [801, 600]),
            Some(Job::Preview { session, previous_sha256: None, previous_resize: None })
                if session.pid == 42
        ));
        assert!(
            refresh_job(&mut tab, size).is_none(),
            "one read per selection"
        );
        tab.preview_recovery = None;
        tab.request_preview_recovery();
        assert!(
            refresh_job(&mut tab, size).is_none(),
            "session errors cannot arm preview"
        );
    }

    #[test]
    fn stale_mapped_preview_keeps_recording_and_waits_for_passive_selection() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let size = [800, 600];
        let session = remote_client::owned_session_fixture();
        app.pending = Some(0);
        app.viewport = Some(size);
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].recording = Some(RecordingStatus {
            active: true,
            message: "Recording".into(),
            directory: None,
            recording_directory: None,
        });
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewUnavailable {
                    code: "STALE_GEOMETRY",
                    previous_resize: None,
                    recording: None,
                }),
                failure: None,
            },
        );
        assert!(app.tabs[0].recording_active());
        assert!(
            app.tabs[0]
                .error
                .as_deref()
                .is_some_and(|error| error.contains("STALE_GEOMETRY"))
        );
        assert!(app.displayed_input_view().is_none());
        assert!(refresh_job(&mut app.tabs[0], size).is_none());
        app.select(&mut cx, 0);
        assert!(matches!(
            refresh_job(&mut app.tabs[0], size),
            Some(Job::Preview {session: target, previous_sha256: None, previous_resize: None })
                if target == session
        ));
        assert!(refresh_job(&mut app.tabs[0], size).is_none());
    }

    #[test]
    fn capture_recovery_after_viewport_change_reads_and_shows_one_passive_frame() {
        use makepad_widgets::makepad_draw::image_cache::ImageBuffer;

        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let old_size = [800, 600];
        let requested = [801, 600];
        let latest = [802, 600];
        let session = remote_client::owned_session_fixture();
        let mut neighbor = session.clone();
        neighbor.id = "app_00000000000000000000000000000002".into();
        neighbor.pid += 1;
        app.tabs[0].session = Some(session.clone());
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: [2, 2],
            sha256: "neighbor-frame".into(),
        });
        let neighbor_revision = app.tabs[1].frame_revision;

        app.pending = Some(0);
        app.viewport = Some(requested);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewUnavailable {
                    code: "CAPTURE_UNVERIFIED",
                    previous_resize: Some((
                        ResizeGeometry {
                            requested: old_size,
                            layout: [800.0, 600.0],
                            dpi: 1.0,
                        },
                        old_size,
                    )),
                    recording: None,
                }),
                failure: None,
            },
        );
        assert!(app.tabs[0].frame.is_none() && app.tabs[0].error.is_some());
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());

        app.select(&mut cx, 0);
        let job = refresh_job(&mut app.tabs[0], requested);
        assert!(
            matches!(
                job,
                Some(Job::Preview { session: target, previous_sha256: None, previous_resize: None })
                    if target == session
            ),
            "an explicit selection must request a fresh frame without the obsolete mapping"
        );
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());
        app.tabs[0].close_requested = true;
        assert!(!app.tabs[0].accepts_recovery_frame());
        app.tabs[0].close_requested = false;
        app.tabs[0].session = Some(neighbor.clone());
        assert!(!app.tabs[0].accepts_recovery_frame());
        app.tabs[0].session = Some(session.clone());

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewUnavailable {
                    code: "CAPTURE_UNVERIFIED",
                    previous_resize: None,
                    recording: None,
                }),
                failure: None,
            },
        );
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());
        app.select(&mut cx, 0);
        assert!(matches!(
            refresh_job(&mut app.tabs[0], requested),
            Some(Job::Preview { session: target, previous_sha256: None, previous_resize: None })
                if target == session
        ));
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());

        app.pending = Some(0);
        app.viewport = Some(latest);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::Frame(
                    Frame {
                        sequence: FrameSequence::Legacy,
                        resize: None,
                        pixels: [1, 1],
                        sha256: "recovered-frame".into(),
                    },
                    ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
                )),
                failure: None,
            },
        );
        let recovered = &app.tabs[0];
        assert_eq!(app.displayed, Some((0, "recovered-frame".into())));
        assert!(recovered.error.is_none() && !recovered.has_unresolved_outcome());
        assert!(recovered.session.as_ref() == Some(&session));
        assert!(app.displayed_input_view().is_none());
        assert!(app.drawn_input.is_none() && app.human_inputs.is_empty());
        assert!(matches!(
            refresh_job(&mut app.tabs[0], latest),
            Some(Job::Resize { session: target, size }) if target == session && size == latest
        ));
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
        assert_eq!(app.tabs[1].frame_revision, neighbor_revision);
        assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor-frame");
    }

    #[test]
    fn stale_geometry_refusal_fences_input_until_a_fresh_mapped_frame() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let requested = [800, 600];
        let geometry = ResizeGeometry {
            requested,
            layout: [800.0, 600.0],
            dpi: 1.0,
        };
        let frame = || Frame {
            sequence: FrameSequence::Observed(4),
            resize: Some(geometry),
            pixels: [1, 1],
            sha256: "same-frame".into(),
        };
        let image = || ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap();
        let session = remote_client::owned_session_fixture();
        let mut neighbor = session.clone();
        neighbor.id = "app_neighbor".into();
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].recording = Some(RecordingStatus {
            active: true,
            message: "Recording".into(),
            directory: None,
            recording_directory: None,
        });
        app.viewport = Some(requested);
        app.tabs[0].install_frame(&mut cx, frame(), image());
        app.show_selected(&mut cx);
        let old = app.displayed_input_view().unwrap();
        let texture = app.tabs[0].texture.as_ref().unwrap().texture_id();
        app.human_inputs
            .push_back((old.clone(), Input::Text("queued".into())));

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::Input {
                    result: Err(remote_client::STALE_INPUT_GEOMETRY.into()),
                    recording: None,
                }),
                failure: None,
            },
        );
        assert_eq!(app.displayed, Some((0, "same-frame".into())));
        assert!(
            app.displayed_input_view().is_none(),
            "The obsolete projection admitted input after redraw"
        );
        assert!(app.human_inputs.is_empty() && app.drawn_input.is_none());
        assert!(app.tabs[0].recording_active());
        assert!(!app.tabs[0].has_unresolved_outcome());
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));

        app.tabs[0].resync = true;
        assert!(matches!(
            refresh_job(&mut app.tabs[0], requested),
            Some(Job::Preview {
                session: selected,
                previous_sha256: None,
                previous_resize: Some((observed, [1, 1])),
            }) if selected == session && observed == geometry
        ));

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewUnchanged {
                    sha256: "same-frame".into(),
                    sequence: FrameSequence::Observed(4),
                }),
                failure: None,
            },
        );
        assert!(app.displayed_input_view().is_none());

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::Frame(frame(), image())),
                failure: None,
            },
        );
        let current = app.displayed_input_view().unwrap();
        assert_eq!(current.frame_sequence, old.frame_sequence);
        assert_ne!(current.frame_revision, old.frame_revision);
        assert_eq!(app.tabs[0].texture.as_ref().unwrap().texture_id(), texture);
        assert!(app.tabs[0].input_error.is_none());
        assert!(app.tabs[0].recording_active());
    }

    #[test]
    fn compact_resize_storage_refusal_keeps_passive_frames_and_fences_input() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let requested = [800, 600];
        let next_size = [801, 600];
        let session = remote_client::owned_session_fixture();
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].recording = Some(RecordingStatus {
            active: true,
            message: "Recording".into(),
            directory: None,
            recording_directory: None,
        });
        app.viewport = Some(requested);
        app.tabs[0].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: [1, 1],
                sha256: "previous".into(),
            },
            ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
        );
        app.show_selected(&mut cx);
        let input = app.displayed_input_view().unwrap();
        app.human_inputs
            .push_back((input.clone(), Input::Text("fixture".into())));
        app.human_inputs.push_back((
            input,
            Input::Click {
                point: dvec2(20.0, 10.0),
                button: 0,
                modifiers: KeyModifiers::default(),
            },
        ));

        app.pending = Some(0);
        app.viewport = Some(next_size);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::ResizeStorageRefused {
                    session: session.clone(),
                    requested,
                    code: "STORAGE_PRESSURE",
                }),
                failure: None,
            },
        );
        assert!(app.tabs[0].recording_active());
        assert!(app.tabs[0].frame.is_none() && app.displayed_input_view().is_none());
        assert!(app.human_inputs.is_empty() && app.drawn_input.is_none());
        assert!(!app.tabs[0].has_unresolved_outcome());
        assert!(matches!(
            refresh_job(&mut app.tabs[0], next_size),
            Some(Job::Resize { session: target, size }) if target == session && size == next_size
        ));

        app.viewport = Some(requested);
        assert!(matches!(
            refresh_job(&mut app.tabs[0], requested),
            Some(Job::Preview { session: target, previous_sha256: None, previous_resize: None })
                if target == session
        ));
        for (digest, color) in [
            ("passive-one", [255, 0, 0, 255]),
            ("passive-two", [0, 0, 255, 255]),
        ] {
            app.pending = Some(0);
            app.apply_completion(
                &mut cx,
                Completion {
                    slot: 0,
                    result: Ok(Reply::Frame(
                        Frame {
                            sequence: FrameSequence::Legacy,
                            resize: None,
                            pixels: [1, 1],
                            sha256: digest.into(),
                        },
                        ImageBuffer::new(&color, 1, 1).unwrap(),
                    )),
                    failure: None,
                },
            );
            assert_eq!(app.displayed, Some((0, digest.into())));
            assert!(app.displayed_input_view().is_none());
            app.select(&mut cx, 1);
            app.select(&mut cx, 0);
            assert!(matches!(
                refresh_job(&mut app.tabs[0], requested),
                Some(Job::Preview { session: target, previous_sha256: Some(sha), previous_resize: None })
                    if target == session && sha == digest
            ));
        }
        app.tabs[0].close_requested = true;
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());
        app.tabs[0].close_requested = false;
        app.tabs[0].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested: next_size,
                layout: [801.0, 600.0],
                dpi: 1.0,
            }),
            pixels: [1, 1],
            sha256: "mapped".into(),
        });
        assert!(app.tabs[0].resize_storage_refusal.is_none());
    }

    #[test]
    fn compact_resize_storage_refusal_stays_with_a_hidden_exact_session() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let requested = [800, 600];
        let session = remote_client::owned_session_fixture();
        let mut neighbor = session.clone();
        neighbor.id = "app_00000000000000000000000000000002".into();
        neighbor.pid += 1;
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].hidden = true;
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[1].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: [1, 1],
                sha256: "neighbor".into(),
            },
            ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
        );
        app.selected = 1;
        app.viewport = Some(requested);
        app.show_selected(&mut cx);
        let neighbor_view = app.displayed_input_view().unwrap();
        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::ResizeStorageRefused {
                    session: session.clone(),
                    requested,
                    code: "STORAGE_UNVERIFIED",
                }),
                failure: None,
            },
        );
        assert!(
            app.displayed_input_view()
                .is_some_and(|view| view == neighbor_view)
        );
        assert!(!app.tabs[1].complete_resize_storage_refusal(
            &session,
            requested,
            "STORAGE_PRESSURE"
        ));
        assert!(app.tabs[1].resize_storage_refusal.is_none());
        assert!(refresh_job(&mut app.tabs[0], requested).is_none());
        app.select(&mut cx, 0);
        assert!(matches!(
            refresh_job(&mut app.tabs[0], requested),
            Some(Job::Preview { session: target, previous_sha256: None, previous_resize: None })
                if target == session
        ));
        app.tabs[0].finish_disconnection(None, None);
        assert!(app.tabs[0].resize_storage_refusal.is_none());
    }

    #[cfg(windows)]
    pub(super) fn assert_raw_control_response_in_tab(
        case: &str,
        session: Session,
        reply: Reply,
        downgraded: bool,
        expected_code: &str,
    ) {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let size = [800, 600];
        app.viewport = Some(size);
        let mut neighbor = remote_client::owned_session_fixture();
        neighbor.id = "app_00000000000000000000000000000002".into();
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested: size,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: size,
                sha256: "mapped".into(),
            },
            ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
        );
        let texture = app.tabs[0].texture.as_ref().unwrap().texture_id();
        app.show_selected(&mut cx);
        let mapped = app.displayed_input_view().unwrap();
        app.human_inputs
            .push_back((mapped, Input::Text("fixture".into())));
        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(reply),
                failure: None,
            },
        );

        let tab = &app.tabs[0];
        let current = tab.session.as_ref().unwrap();
        assert_eq!(current.id, session.id);
        assert_eq!(current.pid, session.pid);
        assert_eq!(
            (current.input_allowed, current.resize_allowed),
            (!downgraded, !downgraded),
            "{case}"
        );
        assert_eq!(
            tab.frame.as_ref().unwrap().resize.is_none(),
            downgraded,
            "{case}"
        );
        assert_eq!(
            tab.texture.as_ref().unwrap().texture_id(),
            texture,
            "{case}"
        );
        assert_eq!(app.displayed, Some((0, "mapped".into())));
        assert_eq!(
            tab.input_error.as_deref(),
            Some(format!("MSS · {expected_code}").as_str()),
            "{case}"
        );
        assert_eq!(
            tab.has_unresolved_outcome(),
            expected_code == "OUTCOME_UNKNOWN",
            "{case}"
        );
        assert!(app.human_inputs.is_empty());
        if downgraded {
            assert!(app.displayed_input_view().is_none());
            assert!(matches!(
                refresh_job(&mut app.tabs[0], [801, 600]),
                Some(Job::Preview { session: target, previous_resize: None, .. })
                    if target.id == session.id && !target.resize_allowed && !target.input_allowed
            ));
        }
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
    }

    #[cfg(windows)]
    pub(super) fn assert_prior_unknown_has_explicit_passive_recovery(
        session: Session,
        refusal: Reply,
        passive_frame: Reply,
    ) {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let size = [800, 600];
        let mut app = app_without_worker();
        app.viewport = Some(size);
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].install_frame(
            &mut cx,
            Frame {
                sequence: FrameSequence::Observed(7),
                resize: Some(ResizeGeometry {
                    requested: size,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: [1, 1],
                sha256: "old-mapped".into(),
            },
            ImageBuffer::new(&[255, 0, 0, 255], 1, 1).unwrap(),
        );
        let mut neighbor = remote_client::owned_session_fixture();
        neighbor.id = "app_00000000000000000000000000000002".into();
        app.tabs[1].session = Some(neighbor.clone());
        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(refusal),
                failure: None,
            },
        );
        assert!(app.tabs[0].frame.is_none() && app.tabs[0].texture.is_none());
        assert!(app.tabs[0].has_unresolved_outcome());
        assert!(refresh_job(&mut app.tabs[0], size).is_none());
        assert!(app.displayed_input_view().is_none());

        app.select(&mut cx, 0);
        let job = refresh_job(&mut app.tabs[0], size)
            .expect("reselecting should request one passive readback");
        assert!(job.requires_existing_connection());
        assert!(matches!(
            job,
            Job::Preview { session: target, previous_sha256: None, previous_resize: None }
                if target == session
        ));
        assert!(refresh_job(&mut app.tabs[0], size).is_none());

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(passive_frame),
                failure: None,
            },
        );
        let tab = &mut app.tabs[0];
        assert!(
            tab.frame
                .as_ref()
                .is_some_and(|frame| frame.resize.is_none() && frame.pixels == [1, 1])
        );
        assert!(tab.texture.is_some());
        assert!(tab.error.is_none() && tab.preview_recovery.is_none());
        assert_eq!(
            tab.unresolved_outcome.as_deref(),
            Some("MSS · OUTCOME_UNKNOWN · Selected app has an unresolved prior operation")
        );
        assert!(app.displayed_input_view().is_none());
        assert!(matches!(
            refresh_job(&mut app.tabs[0], [801, 600]),
            Some(Job::Preview { session: target, previous_resize: None, .. }) if target == session
        ));
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
    }

    #[test]
    fn resize_readback_recovers_only_by_selection_and_keeps_input_fenced() {
        use makepad_widgets::makepad_draw::image_cache::ImageBuffer;

        let mut cx = Cx::new(Box::new(|_, _| {}));
        let size = [800, 600];
        let new_size = [900, 600];
        let session = remote_client::owned_session_fixture();
        let mut neighbor = session.clone();
        neighbor.id = "app_00000000000000000000000000000002".into();
        neighbor.pid += 1;
        let mut app = App {
            ui: WidgetRef::default(),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: Some(0),
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: Some(size),
            debounce: Timer::default(),
            displayed: Some((0, "old-preview".into())),
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        };
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].texture = Some(Texture::new(&mut cx));
        app.tabs[0].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested: size,
                layout: [800.0, 600.0],
                dpi: 1.0,
            }),
            pixels: size,
            sha256: "old-preview".into(),
        });
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: size,
            sha256: "neighbor".into(),
        });
        let neighbor_revision = app.tabs[1].frame_revision;

        let unknown = "MSS · OUTCOME_UNKNOWN · Resize verification failed";
        app.select(&mut cx, 1);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::ResizeReadbackUnavailable {
                    session: session.clone(),
                    error: unknown.into(),
                    recording: Some(RecordingStatus {
                        active: false,
                        message: "REMOTE_UNAVAILABLE".into(),
                        directory: None,
                        recording_directory: None,
                    }),
                }),
                failure: None,
            },
        );
        assert_eq!(app.selected, 1);
        assert!(app.tabs[0].frame.is_none() && app.tabs[0].texture.is_none());
        assert!(!app.tabs[0].recording.as_ref().unwrap().active);
        assert!(refresh_job(&mut app.tabs[0], new_size).is_none());
        assert!(app.tabs[0].error_status(String::new()).contains(unknown));

        app.select(&mut cx, 0);
        let job = refresh_job(&mut app.tabs[0], new_size).unwrap();
        assert!(job.requires_existing_connection());
        assert!(matches!(
            job,
            Job::Preview { session: target, previous_sha256: None, previous_resize: None }
                if target == session
        ));
        assert!(refresh_job(&mut app.tabs[0], new_size).is_none());

        app.pending = Some(0);
        app.viewport = Some(new_size);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::Frame(
                    Frame {
                        sequence: FrameSequence::Legacy,
                        resize: None,
                        pixels: [1, 1],
                        sha256: "readback-preview".into(),
                    },
                    ImageBuffer::new(&[0, 255, 0, 255], 1, 1).unwrap(),
                )),
                failure: None,
            },
        );
        let tab = &app.tabs[0];
        assert_eq!(app.displayed, Some((0, "readback-preview".into())));
        assert!(tab.frame.as_ref().unwrap().resize.is_none());
        assert!(tab.error.is_none() && tab.preview_recovery.is_none());
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(unknown));
        assert!(app.displayed_input_view().is_none());
        assert!(app.drawn_input.is_none() && app.human_inputs.is_empty());
        assert!(matches!(
            refresh_job(&mut app.tabs[0], [700, 500]),
            Some(Job::Preview { session: target, previous_resize: None, .. }) if target == session
        ));
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
        assert_eq!(app.tabs[1].frame_revision, neighbor_revision);
        assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor");

        // With the original worker missing, even a valid observation job cannot open a peer.
        let job = refresh_job(&mut app.tabs[0], new_size).unwrap();
        assert!(job.requires_existing_connection());
        app.queue(&mut cx, 0, job);
        assert!(app.worker.is_none() && app.pending.is_none());
        assert!(
            app.tabs[0]
                .error
                .as_deref()
                .unwrap()
                .contains("TRANSPORT_LOST")
        );
        assert_eq!(app.tabs[0].unresolved_outcome.as_deref(), Some(unknown));
    }

    #[test]
    fn resize_readback_refuses_changed_session_lifecycle_and_transport_loss() {
        let size = [800, 600];
        let session = remote_client::owned_session_fixture();
        let mut other = session.clone();
        other.pid += 1;
        let unknown = "MSS · OUTCOME_UNKNOWN · Resize verification failed";
        let mut tab = Tab {
            session: Some(session.clone()),
            ..Tab::default()
        };
        assert!(!tab.begin_resize_readback_recovery(other.clone(), unknown.into(), None));
        assert!(!tab.has_unresolved_outcome() && tab.error.is_none());
        assert!(tab.begin_resize_readback_recovery(session.clone(), unknown.into(), None));
        tab.request_preview_recovery();

        tab.close_requested = true;
        assert!(refresh_job(&mut tab, size).is_none());
        assert!(!tab.accepts_recovery_frame());
        tab.close_requested = false;
        tab.detach_requested = true;
        assert!(refresh_job(&mut tab, size).is_none());
        assert!(!tab.accepts_recovery_frame());
        tab.detach_requested = false;

        tab.session = Some(other);
        assert!(refresh_job(&mut tab, size).is_none());
        assert!(!tab.accepts_recovery_frame());
        tab.session = Some(session);
        assert!(
            refresh_job(&mut tab, size).is_none(),
            "the stale request was consumed"
        );
        tab.request_preview_recovery();
        invalidate_worker_tabs(
            std::slice::from_mut(&mut tab),
            Some(0),
            "MSS · TRANSPORT_LOST",
        );
        tab.request_preview_recovery();
        assert!(refresh_job(&mut tab, size).is_none());
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(unknown));

        let mut tab = Tab {
            session: Some(remote_client::owned_session_fixture()),
            ..Tab::default()
        };
        tab.set_session_error(unknown.into());
        tab.request_preview_recovery();
        assert!(
            refresh_job(&mut tab, size).is_none(),
            "text alone cannot enable recovery"
        );
    }

    #[test]
    fn preview_downgrade_keeps_frame_and_schedules_passive_reads() {
        let size = [800, 600];
        let mut session = remote_client::owned_session_fixture();
        session.owner = false;
        let mut tab = Tab {
            session: Some(session),
            frame: Some(Frame {
                sequence: FrameSequence::Legacy,
                resize: Some(ResizeGeometry {
                    requested: size,
                    layout: [800.0, 600.0],
                    dpi: 1.0,
                }),
                pixels: size,
                sha256: "same-fixture".into(),
            }),
            resync: true,
            ..Tab::default()
        };
        tab.downgrade_preview(false);

        assert!(matches!(
            refresh_job(&mut tab, [801, 601]),
            Some(Job::Preview { session, previous_sha256: Some(digest), previous_resize: None })
                if !session.owner && !session.resize_allowed && !session.input_allowed && digest == "same-fixture"
        ));
        assert!(tab.frame.is_some());
    }

    #[test]
    fn verified_participant_resize_consumes_resync_after_input_only_downgrade() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let mut session = remote_client::owned_session_fixture();
        session.owner = false;
        let size = [1, 1];
        let geometry = ResizeGeometry {
            requested: size,
            layout: [1.0, 1.0],
            dpi: 1.0,
        };
        app.viewport = Some(size);
        app.tabs[0].session = Some(session);
        app.tabs[0].resync = true;
        let mut neighbor = remote_client::owned_session_fixture();
        neighbor.id = "app_00000000000000000000000000000002".into();
        app.tabs[1].session = Some(neighbor.clone());

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewDowngraded {
                    frame: Some((
                        Frame {
                            sequence: FrameSequence::Observed(9),
                            resize: Some(geometry),
                            pixels: size,
                            sha256: "verified-resize".into(),
                        },
                        ImageBuffer::new(&[0, 0, 0, 255], 1, 1).unwrap(),
                    )),
                    resize_allowed: true,
                    verified_resize: true,
                    recording: None,
                }),
                failure: None,
            },
        );

        let tab = &mut app.tabs[0];
        assert!(!tab.resync);
        assert!(tab.frame.as_ref().unwrap().resize == Some(geometry));
        assert!(matches!(
            refresh_job(tab, size),
            Some(Job::Preview { session, .. }) if session.resize_allowed && !session.input_allowed
        ));
        assert!(matches!(
            refresh_job(tab, [2, 2]),
            Some(Job::Resize { size: [2, 2], .. })
        ));
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
    }

    #[test]
    fn failed_owned_launch_fences_its_slot_until_explicit_matching_recheck() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let id = "app_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let refusal = JsonValue::deserialize_json_strict(&format!(
            r#"{{"app_id":"{id}","profile":"rudraoffice","state":"CLEANUP_PENDING","startup_failed":true}}"#
        ))
        .unwrap();
        let launch = PendingOwnedLaunch::from_refusal("rudraoffice", &refusal).unwrap();
        let neighbor = remote_client::owned_session_fixture();
        app.tabs[1].session = Some(neighbor.clone());
        app.tabs[0].launch_requested = true;
        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::OwnedLaunchCleanupPending(launch.clone())),
                failure: None,
            },
        );
        assert!(!app.tabs[0].can_connect());
        assert!(!app.tabs[0].launch_requested);
        assert!(app.tabs[0].take_lifecycle_job().is_none());
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));

        app.tabs[2].attach_requested = Some(id.into());
        assert!(take_attach_request(&mut app.tabs, 2).is_none());
        for matching in [false, true] {
            assert!(app.tabs[0].request_owner_close_check(false));
            let job = app.tabs[0].take_lifecycle_job().unwrap();
            assert!(matches!(&job, Job::RecheckOwnedLaunch(receipt) if receipt == &launch));
            assert!(job.requires_existing_connection());
            let result = if matching {
                Reply::OwnedLaunchCleanupSettled {
                    launch: launch.clone(),
                    error: None,
                }
            } else {
                Reply::OwnedCloseUnconfirmed {
                    error: "MSS · CLEANUP_PENDING".into(),
                    recording: None,
                }
            };
            app.pending = Some(0);
            app.apply_completion(
                &mut cx,
                Completion {
                    slot: 0,
                    result: Ok(result),
                    failure: None,
                },
            );
            assert_eq!(app.tabs[0].can_connect(), matching);
            assert_eq!(
                app.tabs[0].pending_owned_launch.as_ref(),
                (!matching).then_some(&launch)
            );
            assert!(app.tabs[0].take_lifecycle_job().is_none());
        }
        app.tabs[0].remember_pending_owned_launch(launch.clone());
        assert!(app.tabs[0].request_owner_close_check(false));
        assert!(app.tabs[0].take_lifecycle_job().is_some());
        let mut unrelated = launch.clone();
        unrelated.id = neighbor.id.clone();
        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::OwnedLaunchCleanupSettled {
                    launch: unrelated,
                    error: None,
                }),
                failure: None,
            },
        );
        assert_eq!(app.tabs[0].pending_owned_launch.as_ref(), Some(&launch));
        assert!(!app.tabs[0].can_connect());
        assert!(!app.tabs[0].request_owner_close_check(false));
        assert!(app.tabs[0].take_lifecycle_job().is_none());
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
    }

    #[test]
    fn ready_launch_transport_loss_fences_only_its_exact_identity() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let neighbor = remote_client::owned_session_fixture();
        let fresh = "app_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let error = "MSS · OUTCOME_UNKNOWN · Owned launch cleanup is unverified";
        let loss = "MSS · TRANSPORT_LOST · Request stopped before a reply was confirmed";
        for (id, duplicate) in [(fresh, false), (neighbor.id.as_str(), true)] {
            let receipt = JsonValue::deserialize_json_strict(&format!(
                r#"{{"app_id":"{id}","profile":"rudraoffice","state":"READY","pid":43,"app_birth_utc":"2026-11-07T07:02:42.3335099Z"}}"#
            ))
            .unwrap();
            let launch = PendingOwnedLaunch::from_ready("rudraoffice", &receipt).unwrap();
            let mut app = app_without_worker();
            app.tabs[1].session = Some(neighbor.clone());
            app.tabs[0].launch_requested = true;
            app.pending = Some(0);
            app.apply_completion(
                &mut cx,
                Completion {
                    slot: 0,
                    result: Ok(Reply::OwnedLaunchCleanupUnverified {
                        launch: launch.clone(),
                        error: error.into(),
                    }),
                    failure: Some(loss.into()),
                },
            );

            let tab = &mut app.tabs[0];
            assert_eq!(
                tab.pending_owned_launch.as_ref(),
                (!duplicate).then_some(&launch)
            );
            assert!(tab.session.is_none());
            assert!(!tab.can_connect());
            assert!(tab.owner_close_recovery == Some(OwnerCloseRecovery::Unverified));
            assert!(!tab.launch_requested);
            assert!(!tab.request_owner_close_check(false));
            assert!(!tab.request_close());
            assert!(tab.take_lifecycle_job().is_none());
            if !duplicate {
                assert!(tab.error_status(String::new()).contains(error));
            }

            assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
            assert!(!app.tabs[1].has_unresolved_outcome());
            app.tabs[2].attach_requested = Some(id.into());
            assert!(take_attach_request(&mut app.tabs, 2).is_none());
        }
    }

    #[test]
    fn attachment_cleanup_requires_fresh_detach_and_exact_receipt() {
        let id = remote_client::owned_session_fixture().id;
        let other = "app_00000000000000000000000000000002";
        let mut tab = Tab::default();
        tab.request_detach(true); // Click while original attach is still running.
        assert!(tab.detach_requested);
        tab.remember_attachment_cleanup(id.clone(), None, None);
        assert!(!tab.can_connect());
        assert!(tab.take_lifecycle_job().is_none());

        tab.request_detach(false);
        assert!(
            matches!(tab.take_lifecycle_job(), Some(Job::RecoverAttachment(target)) if target == id)
        );
        tab.request_detach(true); // Another click while recovery is running cannot queue a replay.
        assert!(tab.take_lifecycle_job().is_none());

        tab.confirm_attachment_release(other);
        assert_eq!(tab.pending_attachment_cleanup.as_deref(), Some(id.as_str()));
        assert!(tab.unresolved_outcome.is_some());
        tab.request_detach(false);
        assert!(tab.take_lifecycle_job().is_none());

        // An exact confirmed terminal receipt is what releases the local reservation.
        tab.confirm_attachment_release(&id);
        assert!(tab.can_connect());
        assert!(tab.pending_attachment_cleanup.is_none());
    }

    #[test]
    fn pending_participant_detach_requires_a_fresh_click_and_releases_only_its_tab() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let mut app = app_without_worker();
        let mut participant = remote_client::owned_session_fixture();
        participant.owner = false;
        let id = participant.id.clone();
        let mut neighbor = remote_client::owned_session_fixture();
        neighbor.id = "app_00000000000000000000000000000002".into();
        app.tabs[0].session = Some(participant);
        app.tabs[1].session = Some(neighbor.clone());

        app.tabs[0].request_detach(false);
        assert!(
            matches!(app.tabs[0].take_lifecycle_job(), Some(Job::Detach(session)) if session.id == id)
        );
        app.pending = Some(0);
        app.tabs[0].request_detach(true);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::AttachmentCleanupPending {
                    id: id.clone(),
                    recording: Some(RecordingStatus {
                        active: false,
                        message: "fixture recording receipt".into(),
                        directory: None,
                        recording_directory: None,
                    }),
                }),
                failure: None,
            },
        );

        let tab = &mut app.tabs[0];
        assert_eq!(tab.pending_attachment_cleanup.as_deref(), Some(id.as_str()));
        assert_eq!(tab.session.as_ref().unwrap().id, id);
        assert!(!tab.has_unresolved_outcome());
        assert!(!tab.can_connect());
        assert!(tab.take_lifecycle_job().is_none());
        assert!(refresh_job(tab, [800, 600]).is_none());
        tab.request_detach(false);
        assert!(
            matches!(tab.take_lifecycle_job(), Some(Job::RecoverAttachment(target)) if target == id)
        );
        tab.request_detach(true);
        assert!(tab.take_lifecycle_job().is_none());

        app.pending = Some(0);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::AttachmentReleased(id)),
                failure: None,
            },
        );
        assert!(app.tabs[0].can_connect());
        assert!(app.tabs[0].error.is_none());
        assert_eq!(
            app.tabs[0].recording.as_ref().unwrap().message,
            "fixture recording receipt"
        );
        assert!(app.tabs[1].session.as_ref() == Some(&neighbor));
        assert!(lifecycle_requested(&app.tabs).is_none());
    }

    #[test]
    fn attachment_unverified_keeps_the_original_view_and_never_queues_another_detach() {
        let mut participant = remote_client::owned_session_fixture();
        participant.owner = false;
        let id = participant.id.clone();
        let mut tab = Tab {
            session: Some(participant),
            ..Tab::default()
        };
        let mut other = Tab {
            session: Some(remote_client::owned_session_fixture()),
            ..Tab::default()
        };
        other.session.as_mut().unwrap().id = "app_00000000000000000000000000000002".into();

        tab.request_detach(false);
        assert!(matches!(tab.take_lifecycle_job(), Some(Job::Detach(session)) if session.id == id));
        tab.request_detach(true);
        tab.remember_attachment_cleanup(
            id.clone(),
            Some("MSS · OUTCOME_UNKNOWN · fixture reply".into()),
            None,
        );
        assert!(tab.take_lifecycle_job().is_none());
        tab.request_detach(false);
        assert!(tab.take_lifecycle_job().is_none());
        assert_eq!(tab.pending_attachment_cleanup.as_deref(), Some(id.as_str()));
        assert_eq!(tab.session.as_ref().unwrap().id, id);

        other.close_requested = true;
        assert!(
            matches!(other.take_lifecycle_job(), Some(Job::Close(session))
            if session.id == "app_00000000000000000000000000000002")
        );
    }

    #[test]
    fn attachment_cleanup_fences_same_id_queued_in_another_tab() {
        let id = remote_client::owned_session_fixture().id;
        let mut neighbor = remote_client::owned_session_fixture();
        neighbor.id = "app_00000000000000000000000000000002".into();
        let neighbor_id = neighbor.id.clone();
        let mut tabs = [
            Tab::default(),
            Tab {
                attach_requested: Some(id.clone()),
                ..Tab::default()
            },
            Tab {
                session: Some(neighbor),
                ..Tab::default()
            },
        ];
        tabs[0].remember_attachment_cleanup(id.clone(), None, None);
        assert!(take_attach_request(&mut tabs, 1).is_none());
        assert!(tabs[1].attach_requested.is_none());
        assert!(tabs[1].error.as_deref().unwrap().contains("NOT_DISPATCHED"));
        assert_eq!(tabs[2].session.as_ref().unwrap().id, neighbor_id);

        tabs[0].attach_requested = Some(neighbor_id.clone());
        assert!(take_attach_request(&mut tabs, 0).is_none());
        assert_eq!(
            tabs[0].pending_attachment_cleanup.as_deref(),
            Some(id.as_str())
        );
        tabs[0].confirm_attachment_release(&id);
        tabs[1].attach_requested = Some(id.clone());
        assert_eq!(take_attach_request(&mut tabs, 1), Some(id));
    }

    #[test]
    fn failed_closed_resets_only_the_selected_tab_and_keeps_the_error() {
        let mut tabs = [Tab::default(), Tab::default()];
        let session = remote_client::owned_session_fixture();
        tabs[0].session = Some(session.clone());
        tabs[0].recording_description = "selected recording".into();
        tabs[0].unresolved_outcome = Some("MSS · OUTCOME_UNKNOWN · earlier input".into());
        let mut neighbor = session;
        neighbor.id = "app_00000000000000000000000000000002".into();
        neighbor.pid += 1;
        tabs[1].session = Some(neighbor);
        let failure = "MSS · FAILED_CLOSED · App exit confirmed after a lifecycle failure";

        tabs[0].finish_disconnection(None, Some(failure.into()));

        assert!(tabs[0].can_connect());
        assert!(!tabs[0].request_close());
        assert_eq!(tabs[0].error.as_deref(), Some(failure));
        assert_eq!(tabs[0].recording_description, "selected recording");
        assert_eq!(
            tabs[0].unresolved_outcome.as_deref(),
            Some("MSS · OUTCOME_UNKNOWN · earlier input")
        );
        assert_eq!(tabs[1].session.as_ref().unwrap().pid, 43);
        assert!(tabs[1].request_close());
    }

    #[test]
    fn settled_owner_close_does_not_keep_its_own_unknown_as_unrelated() {
        let mut tab = Tab {
            session: Some(remote_client::owned_session_fixture()),
            ..Tab::default()
        };
        tab.remember_unconfirmed_close("MSS · OUTCOME_UNKNOWN · close result".into(), None);
        tab.finish_disconnection(None, None);

        assert!(tab.can_connect());
        assert!(tab.unresolved_outcome.is_none());
    }

    #[test]
    fn unconfirmed_close_discards_a_queued_repeat_for_this_tab() {
        for error in [
            "MSS · CLEANUP_PENDING",
            "MSS · OUTCOME_UNKNOWN · close result",
        ] {
            let mut tab = Tab {
                session: Some(remote_client::owned_session_fixture()),
                unresolved_outcome: Some("MSS · OUTCOME_UNKNOWN · separate input".into()),
                ..Tab::default()
            };
            assert!(tab.request_close(), "earlier input is not a close receipt");
            assert!(matches!(tab.take_lifecycle_job(), Some(Job::Close(_))));
            assert!(
                tab.request_close(),
                "additional click while awaiting a result"
            );
            tab.remember_unconfirmed_close(error.into(), None);
            assert!(tab.take_lifecycle_job().is_none());
            assert!(!tab.request_close());
            assert!(!tab.can_connect());
            assert_eq!(tab.error.as_deref(), Some(error));
        }
    }

    #[test]
    fn owner_close_recheck_dispatches_only_one_explicit_original_slot_job() {
        let mut tabs = [Tab::default(), Tab::default()];
        let session = remote_client::owned_session_fixture();
        tabs[1].session = Some(session.clone());
        assert!(!tabs[1].request_owner_close_check(false));
        tabs[1].remember_unconfirmed_close("MSS · CLEANUP_PENDING".into(), None);

        assert_eq!(lifecycle_requested(&tabs), None);
        assert!(refresh_job(&mut tabs[1], [800, 600]).is_none());
        assert!(!tabs[1].request_owner_close_check(true));
        assert!(tabs[1].request_owner_close_check(false));
        assert!(!tabs[1].request_owner_close_check(false));
        let slot = lifecycle_requested(&tabs).unwrap();
        assert_eq!(slot, 1);
        let job = tabs[slot].take_lifecycle_job().unwrap();
        assert!(job.requires_existing_connection());
        assert!(matches!(
            job,
            Job::RecheckOwnedClose(owned) if owned.id == session.id && owned.pid == session.pid
        ));
        assert_eq!(lifecycle_requested(&tabs), None);
        assert!(!tabs[1].request_owner_close_check(false));
        assert!(!tabs[1].request_close());
        assert!(tabs[0].session.is_none());

        // Only a confirmed pending reply makes another manual check available.
        tabs[1].remember_unconfirmed_close("MSS · CLEANUP_PENDING".into(), None);
        assert_eq!(lifecycle_requested(&tabs), None);
        assert!(tabs[1].request_owner_close_check(false));
        invalidate_worker_tabs(
            &mut tabs,
            Some(1),
            "MSS · OUTCOME_UNKNOWN · connection lost",
        );
        assert_eq!(lifecycle_requested(&tabs), None);
        assert!(!tabs[1].request_owner_close_check(false));
        assert!(!tabs[1].can_connect());
        assert!(!tabs[1].request_close());
        assert!(tabs[1].unresolved_outcome.is_none());
    }

    #[test]
    fn newer_viewport_retires_old_preview_and_keeps_the_recording() {
        let session = remote_client::owned_session_fixture();
        let requested = [800, 600];
        let viewport = [900, 600];
        let old_preview = Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested,
                layout: [800.0, 600.0],
                dpi: 1.0,
            }),
            pixels: requested,
            sha256: "old-preview".into(),
        };
        let mut tab = Tab {
            session: Some(session.clone()),
            frame: Some(old_preview),
            recording: Some(RecordingStatus {
                active: true,
                message: "fixture recording".into(),
                directory: None,
                recording_directory: None,
            }),
            ..Tab::default()
        };
        let mut other = session.clone();
        other.pid += 1;
        assert!(!tab.complete_preview_mapping_change(&other, requested, Some(viewport)));
        assert_eq!(tab.frame.as_ref().unwrap().sha256, "old-preview");

        assert!(tab.complete_preview_mapping_change(&session, requested, Some(viewport)));
        assert!(tab.frame.is_none());
        assert!(tab.error.is_none());
        assert!(tab.recording.as_ref().unwrap().active);
        assert!(matches!(
            refresh_job(&mut tab, viewport),
            Some(Job::Resize { size, .. }) if size == viewport
        ));
    }

    #[test]
    fn preview_mapping_change_keeps_unresolved_input_and_lifecycle_guards() {
        let session = remote_client::owned_session_fixture();
        let requested = [800, 600];
        let viewport = [900, 600];
        let mut tab = Tab {
            session: Some(session.clone()),
            ..Tab::default()
        };
        let error = "MSS · OUTCOME_UNKNOWN · fixture input";
        tab.set_input_error(Some(error.into()));
        assert!(tab.complete_preview_mapping_change(&session, requested, Some(viewport)));
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(error));
        assert!(matches!(
            refresh_job(&mut tab, viewport),
            Some(Job::Preview {
                previous_resize: None,
                ..
            })
        ));
        assert!(tab.request_close());
        assert!(refresh_job(&mut tab, viewport).is_none());
        assert!(matches!(
            take_next_lifecycle_job(&mut [tab]),
            Some((0, Job::Close(_)))
        ));
    }

    #[test]
    fn inactive_mapping_change_recovers_only_after_known_new_viewport() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let requested = [800, 600];
        let newer = [900, 600];
        let session = remote_client::owned_session_fixture();
        let mut app = App {
            ui: WidgetRef::default(),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: Some(0),
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: Some(requested),
            debounce: Timer::default(),
            displayed: Some((0, "retired".into())),
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        };
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested,
                layout: [800.0, 600.0],
                dpi: 1.0,
            }),
            pixels: requested,
            sha256: "retired".into(),
        });
        app.tabs[0].texture = Some(Texture::new(&mut cx));
        app.tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: requested,
            sha256: "neighbor".into(),
        });
        let neighbor_revision = app.tabs[1].frame_revision;
        app.select(&mut cx, 1);
        app.apply_completion(
            &mut cx,
            Completion {
                slot: 0,
                result: Ok(Reply::PreviewMappingChanged {
                    session: session.clone(),
                    requested,
                }),
                failure: None,
            },
        );
        assert_eq!(app.selected, 1);
        assert!(app.tabs[0].frame.is_none() && app.tabs[0].texture.is_none());
        assert_eq!(app.tabs[1].frame_revision, neighbor_revision);
        assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor");

        app.select(&mut cx, 0);
        let tab = &mut app.tabs[app.selected];
        assert!(refresh_job(tab, requested).is_none());
        assert_eq!(
            tab.error.as_deref(),
            Some(remote_client::STALE_PREVIEW_MAPPING)
        );
        tab.hidden = true;
        assert!(refresh_job(tab, newer).is_none());
        tab.hidden = false;
        assert!(tab.request_close());
        assert!(refresh_job(tab, newer).is_none());
        tab.close_requested = false;

        let mut other = session.clone();
        other.pid += 1;
        tab.session = Some(other);
        assert!(
            refresh_job(tab, newer).is_none(),
            "another session cannot use old recovery"
        );
        tab.session = Some(session.clone());

        assert!(matches!(
            refresh_job(tab, newer),
            Some(Job::Resize { session: target, size }) if target == session && size == newer
        ));
        assert!(tab.error.is_none());
    }

    #[test]
    fn uncertain_input_keeps_mapping_recovery_and_later_refresh_read_only() {
        let session = remote_client::owned_session_fixture();
        let mut tab = Tab {
            session: Some(session.clone()),
            ..Tab::default()
        };
        let unknown = "MSS · OUTCOME_UNKNOWN · fixture input";
        tab.set_input_error(Some(unknown.into()));
        assert!(tab.complete_preview_mapping_change(&session, [800, 600], None));

        assert!(matches!(
            refresh_job(&mut tab, [900, 600]),
            Some(Job::Preview {
                previous_resize: None,
                previous_sha256: None,
                ..
            })
        ));
        tab.replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: [900, 600],
            sha256: "readonly".into(),
        });
        tab.set_input_error(None);
        assert!(matches!(
            refresh_job(&mut tab, [901, 600]),
            Some(Job::Preview { .. })
        ));
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(unknown));
    }

    #[test]
    fn unresolved_preview_refreshes_same_pixels_without_resize_mapping() {
        let session = remote_client::owned_session_fixture();
        let original = [800, 600];
        let enlarged = [900, 600];
        let mut tab = Tab {
            session: Some(session.clone()),
            ..Tab::default()
        };
        tab.replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: Some(ResizeGeometry {
                requested: original,
                layout: [800.0, 600.0],
                dpi: 1.0,
            }),
            pixels: original,
            sha256: "same-pixels".into(),
        });

        assert!(matches!(
            refresh_job(&mut tab, enlarged),
            Some(Job::Resize { size, .. }) if size == enlarged
        ));
        let unknown = "MSS · OUTCOME_UNKNOWN · fixture input";
        tab.set_input_error(Some(unknown.into()));
        assert!(matches!(
            refresh_job(&mut tab, enlarged),
            Some(Job::Preview {
                session: target,
                previous_sha256: None,
                previous_resize: None,
            }) if target == session
        ));
        tab.replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: original,
            sha256: "same-pixels".into(),
        });
        assert!(matches!(
            refresh_job(&mut tab, enlarged),
            Some(Job::Preview {
                session: target,
                previous_sha256: Some(digest),
                previous_resize: None,
            }) if target == session && digest == "same-pixels"
        ));
        assert_eq!(tab.unresolved_outcome.as_deref(), Some(unknown));
    }

    #[test]
    fn unresolved_preview_displays_verified_frame_without_input_mapping() {
        let mut cx = Cx::new(Box::new(|_, _| {}));
        let viewport = [900, 600];
        let session = remote_client::owned_session_fixture();
        let mut app = App {
            ui: WidgetRef::default(),
            worker: None,
            tabs: std::array::from_fn(|_| Tab::default()),
            selected: 0,
            pending: None,
            pending_timer: Timer::default(),
            close_deadline: None,
            viewport: Some(viewport),
            debounce: Timer::default(),
            displayed: None,
            drawn_input: None,
            press: None,
            human_inputs: VecDeque::new(),
            last_recorded_move: None,
            explorer: ExplorerView::default(),
        };
        app.tabs[0].session = Some(session.clone());
        app.tabs[0].texture = Some(Texture::new(&mut cx));
        app.tabs[0].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: [800, 600],
            sha256: "owned-frame".into(),
        });
        app.tabs[1].replace_frame(Frame {
            sequence: FrameSequence::Legacy,
            resize: None,
            pixels: viewport,
            sha256: "neighbor-frame".into(),
        });
        let neighbor_revision = app.tabs[1].frame_revision;
        app.show_selected(&mut cx);
        assert!(
            app.displayed.is_none(),
            "the normal resize view requires a mapping"
        );

        let unknown = "MSS · OUTCOME_UNKNOWN · fixture input";
        app.tabs[0].set_input_error(Some(unknown.into()));
        app.show_selected(&mut cx);
        assert_eq!(app.displayed, Some((0, "owned-frame".into())));
        assert!(app.displayed_input_view().is_none());
        assert!(app.drawn_input.is_none() && app.human_inputs.is_empty());
        assert_eq!(app.tabs[0].unresolved_outcome.as_deref(), Some(unknown));
        assert!(app.tabs[0].session.as_ref() == Some(&session));
        assert_eq!(app.tabs[1].frame_revision, neighbor_revision);
        assert_eq!(app.tabs[1].frame.as_ref().unwrap().sha256, "neighbor-frame");

        app.tabs[0].frame.as_mut().unwrap().resize = Some(ResizeGeometry {
            requested: viewport,
            layout: [900.0, 600.0],
            dpi: 1.0,
        });
        assert!(
            app.displayed_input_view().is_none(),
            "an old mapping cannot reenable input"
        );
    }

    #[test]
    fn unchanged_or_missing_viewport_does_not_recover_preview_mapping() {
        let session = remote_client::owned_session_fixture();
        let requested = [800, 600];
        for viewport in [None, Some(requested)] {
            let mut tab = Tab {
                session: Some(session.clone()),
                ..Tab::default()
            };
            assert!(tab.complete_preview_mapping_change(&session, requested, viewport));
            assert_eq!(
                tab.error.as_deref(),
                Some(remote_client::STALE_PREVIEW_MAPPING)
            );
            assert!(refresh_job(&mut tab, requested).is_none());
        }
    }

    #[test]
    fn completed_preview_detects_waiting_lifecycle_before_refresh() {
        let mut tabs = [Tab::default(), Tab::default(), Tab::default()];
        let mut read_only = remote_client::owned_session_fixture();
        read_only.resize_allowed = false;
        tabs[0].session = Some(read_only);
        assert!(matches!(
            refresh_job(&mut tabs[0], [800, 600]),
            Some(Job::Preview { .. })
        ));
        assert_eq!(lifecycle_requested(&tabs), None);
        tabs[2].close_requested = true;
        assert_eq!(lifecycle_requested(&tabs), Some(2));
        tabs[2].close_requested = false;
        tabs[1].detach_requested = true;
        assert_eq!(lifecycle_requested(&tabs), Some(1));
    }

    #[test]
    fn stale_detach_cannot_delay_the_next_valid_lifecycle_job() {
        let mut tabs = [Tab::default(), Tab::default()];
        tabs[0].request_detach(true);
        tabs[0].set_session_error("MSS · NOT_ATTACHED".into());
        let owned = remote_client::owned_session_fixture();
        let expected_id = owned.id.clone();
        tabs[1].session = Some(owned);
        assert!(tabs[1].request_close());
        assert_eq!(lifecycle_requested(&tabs), Some(0));

        let Some((slot, Job::Close(session))) = take_next_lifecycle_job(&mut tabs) else {
            panic!("the next tab's authorized close must be scheduled");
        };
        assert_eq!(slot, 1);
        assert_eq!(session.id, expected_id);
        assert!(!tabs[0].detach_requested);
        assert!(take_next_lifecycle_job(&mut tabs).is_none());
    }

    #[test]
    fn viewport_geometry_uses_layout_points_and_rejects_empty_areas() {
        assert_eq!(viewport_points(dvec2(800.9, 600.4)), Some([800, 600]));
        assert_eq!(viewport_points(dvec2(0., 600.)), None);
        assert_eq!(viewport_points(dvec2(800., f64::NAN)), None);
        assert_eq!(viewport_points(dvec2(16385., 1.)), None);
    }
}
