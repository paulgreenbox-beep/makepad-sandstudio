use std::{
    env, fs,
    io::{self, Read},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

pub struct RuntimePaths {
    pub code: PathBuf,
    pub data: PathBuf,
}

impl RuntimePaths {
    pub fn resolve() -> Result<Self, String> {
        let executable = env::current_exe().map_err(|error| error.to_string())?;
        let folder = executable
            .parent()
            .ok_or("MSS executable directory is unavailable")?;
        Self::resolve_from(
            folder,
            env::var_os("MSS_RUNTIME_ROOT").map(PathBuf::from),
            env::var_os("MSS_DATA_ROOT").map(PathBuf::from),
            env::var_os("LOCALAPPDATA").map(PathBuf::from),
        )
    }

    fn resolve_from(
        folder: &Path,
        code_override: Option<PathBuf>,
        data_override: Option<PathBuf>,
        local_app_data: Option<PathBuf>,
    ) -> Result<Self, String> {
        let code = code_override
            .or_else(|| {
                folder
                    .join("MSS_MCP/tools/mss_universal.py")
                    .is_file()
                    .then(|| folder.to_path_buf())
            })
            .or_else(|| {
                folder
                    .ancestors()
                    .find(|directory| is_source_checkout(directory))
                    .map(Path::to_path_buf)
            })
            .ok_or("MSS runtime files were not found next to the executable")?;
        if !code.is_absolute() || !code.join("MSS_MCP/tools/mss_universal.py").is_file() {
            return Err("MSS_RUNTIME_ROOT must identify the installed MSS runtime".into());
        }
        let data = data_override
            .or_else(|| is_source_checkout(&code).then(|| code.clone()))
            .or_else(|| local_app_data.map(|path| path.join("Makepad SandStudio")))
            .ok_or("The MSS user data directory is unavailable")?;
        if !valid_data_root(&data) {
            return Err("MSS_DATA_ROOT must be an absolute local data directory".into());
        }
        Ok(Self { code, data })
    }

    pub fn python(&self) -> Result<PathBuf, String> {
        if let Some(path) = env::var_os("MSS_DESKTOP_PYTHON") {
            let path = PathBuf::from(path);
            if path.is_absolute() && path.is_file() {
                return Ok(path);
            }
            return Err("MSS_DESKTOP_PYTHON must identify an installed Python executable".into());
        }
        let executable = if cfg!(windows) {
            "python.exe"
        } else {
            "python3"
        };
        env::var_os("PATH")
            .into_iter()
            .flat_map(|value| env::split_paths(&value).collect::<Vec<_>>())
            .filter(|path| path.is_absolute() && !path.ends_with("Microsoft/WindowsApps"))
            .map(|path| path.join(executable))
            .find(|path| path.is_file())
            .ok_or_else(|| {
                "Install Python 3.12+ or set MSS_DESKTOP_PYTHON to its absolute executable path"
                    .into()
            })
    }

    pub fn proof(&self, name: &str) -> Result<PathBuf, String> {
        let path = self.data.join("proof").join(name);
        for ancestor in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
            match fs::symlink_metadata(ancestor) {
                Ok(metadata) if metadata.is_dir() && !is_reparse(&metadata) => {}
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                    match fs::create_dir(ancestor) {
                        Ok(()) => {}
                        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
                        Err(error) => return Err(error.to_string()),
                    }
                    let metadata =
                        fs::symlink_metadata(ancestor).map_err(|error| error.to_string())?;
                    if !metadata.is_dir() || is_reparse(&metadata) {
                        return Err(
                            "MSS data directories must be local directories without reparse points"
                                .into(),
                        );
                    }
                }
                _ => {
                    return Err(
                        "MSS data directories must be local directories without reparse points"
                            .into(),
                    );
                }
            }
        }
        Ok(path)
    }
}

const QUOTA_POLICY: &str = "mss-storage-quota.json";
const QUOTA_LEDGER: &str = "MSS_MCP/profiles/local.shared/storage-quota.sqlite3";
const QUOTA_UNVERIFIED: &str = "STORAGE_QUOTA_UNVERIFIED: Could not confirm MSS storage quota";
const QUOTA_EXHAUSTED: &str = "STORAGE_QUOTA_EXHAUSTED: The shared MSS storage quota is full";

pub(super) struct StorageReservation {
    runtime: RuntimePaths,
    token: Option<String>,
}

impl StorageReservation {
    pub(super) fn reserve(proof_root: &Path, bytes: u64) -> Result<Option<Self>, String> {
        let Some(proof) = proof_root.parent().filter(|path| path.ends_with("proof")) else {
            return Ok(None);
        };
        if !matches!(
            proof_root.file_name().and_then(|name| name.to_str()),
            Some("human-action-recording" | "codex-demonstration-handoff" | "explorer-dialogs")
        ) {
            return Ok(None);
        }
        let data = proof.parent().ok_or(QUOTA_UNVERIFIED)?;
        // A missing policy must still consult the coordinator if it has a ledger or sidecars.
        if !quota_artifacts_present(data)? {
            return Ok(None);
        }
        let runtime = RuntimePaths::resolve().map_err(|_| QUOTA_UNVERIFIED)?;
        if fs::canonicalize(&runtime.data).map_err(|_| QUOTA_UNVERIFIED)?
            != fs::canonicalize(data).map_err(|_| QUOTA_UNVERIFIED)?
        {
            return Err(QUOTA_UNVERIFIED.into());
        }
        let reply = quota_command(&runtime, "--storage-quota-reserve", &bytes.to_string())?;

        let token = reply
            .strip_prefix("OK ")
            .filter(|token| {
                token.len() == 32
                    && token
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            })
            .ok_or(QUOTA_UNVERIFIED)?;
        Ok(Some(Self {
            runtime,
            token: Some(token.into()),
        }))
    }

    pub(super) fn retain(mut self) {
        // The charge survives an unconfirmed producer without requesting a release.
        self.token = None;
    }
}

impl Drop for StorageReservation {
    fn drop(&mut self) {
        if let Some(token) = self.token.take()
            && !matches!(
                quota_command(&self.runtime, "--storage-quota-release", &token),
                Ok(reply) if reply == "OK"
            )
        {
            // A failed or ambiguous release is never retried and leaves the charge recoverable.
            eprintln!("MSS · STORAGE_QUOTA_UNVERIFIED · Storage reservation release unconfirmed");
        }
    }
}

fn quota_artifacts_present(data: &Path) -> Result<bool, String> {
    if quota_path_present(&data.join(QUOTA_POLICY))? {
        return Ok(true);
    }
    for suffix in ["", "-journal", "-wal", "-shm"] {
        if quota_path_present(&data.join(format!("{QUOTA_LEDGER}{suffix}")))? {
            return Ok(true);
        }
    }
    Ok(false)
}

fn quota_path_present(path: &Path) -> Result<bool, String> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(_) => Err(QUOTA_UNVERIFIED.into()),
    }
}

fn quota_command(runtime: &RuntimePaths, operation: &str, value: &str) -> Result<String, String> {
    let python = runtime.python().map_err(|_| QUOTA_UNVERIFIED)?;
    let mut command = Command::new(python);
    command
        .args(["-I", "-B"])
        .arg(runtime.code.join("MSS_MCP/tools/mss_universal.py"))
        .args([operation, value])
        .env("MSS_DATA_ROOT", &runtime.data)
        .env_remove("OPENAI_API_KEY")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let mut child = command.spawn().map_err(|_| QUOTA_UNVERIFIED)?;
    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            // The helper allows two seconds each for acquiring the ledger and measuring it.
            Ok(None) if started.elapsed() < Duration::from_secs(5) => {
                thread::sleep(Duration::from_millis(10));
            }
            _ => {
                let _ = child.kill();
                let _ = child.try_wait();
                return Err(QUOTA_UNVERIFIED.into());
            }
        }
    };
    let mut output = String::new();
    child
        .stdout
        .take()
        .ok_or(QUOTA_UNVERIFIED)?
        .take(128)
        .read_to_string(&mut output)
        .map_err(|_| QUOTA_UNVERIFIED)?;
    let reply = output.trim_end_matches(['\r', '\n']);
    if status.success() {
        Ok(reply.into())
    } else if reply == "STORAGE_QUOTA_EXHAUSTED" {
        Err(QUOTA_EXHAUSTED.into())
    } else {
        Err(QUOTA_UNVERIFIED.into())
    }
}

fn is_source_checkout(directory: &Path) -> bool {
    [
        "Cargo.toml",
        "MSS_Desktop/Cargo.toml",
        "MSS_MCP/tools/mss_universal.py",
    ]
    .iter()
    .all(|name| directory.join(name).is_file())
}

pub(super) fn valid_data_root(path: &Path) -> bool {
    if !path.is_absolute() {
        return false;
    }

    #[cfg(windows)]
    {
        use std::path::{Component, Prefix};
        path.components().all(|part| match part {
            Component::Prefix(prefix) => matches!(prefix.kind(), Prefix::Disk(_)),
            Component::ParentDir => false,
            Component::Normal(name) => {
                let bytes = name.as_encoded_bytes();
                !bytes.contains(&b':') && !bytes.ends_with(b".") && !bytes.ends_with(b" ")
            }
            _ => true,
        })
    }
    #[cfg(not(windows))]
    true
}

pub(super) fn is_reparse(metadata: &fs::Metadata) -> bool {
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

#[cfg(test)]
mod tests {
    use super::*;

    fn runtime_fixture(root: &Path, source: bool) {
        let tools = root.join("MSS_MCP/tools");
        fs::create_dir_all(&tools).unwrap();
        fs::write(tools.join("mss_universal.py"), []).unwrap();
        if source {
            fs::write(root.join("Cargo.toml"), []).unwrap();
            fs::create_dir(root.join("MSS_Desktop")).unwrap();
            fs::write(root.join("MSS_Desktop/Cargo.toml"), []).unwrap();
        }
    }

    #[test]
    fn runtime_paths_defaults_follow_the_selected_program_root() {
        let fixture = crate::recording::tests::Fixture::new();
        let installed = fixture.0.join("installed");
        let source = fixture.0.join("selected source");
        let local = fixture.0.join("local-app-data");
        runtime_fixture(&installed, false);
        runtime_fixture(&source, true);
        let build = source.join("target/debug");
        fs::create_dir_all(&build).unwrap();

        let paths =
            RuntimePaths::resolve_from(&installed, None, None, Some(local.clone())).unwrap();
        assert_eq!(paths.code, installed);
        assert_eq!(paths.data, local.join("Makepad SandStudio"));
        let overridden =
            RuntimePaths::resolve_from(&installed, Some(source.clone()), None, Some(local.clone()))
                .unwrap();
        assert_eq!(overridden.code, source);
        assert_eq!(overridden.data, source);

        let paths = RuntimePaths::resolve_from(&build, None, None, None).unwrap();
        assert_eq!(paths.code, source);
        assert_eq!(paths.data, source);

        let explicit = fixture.0.join("new data Пример");
        let paths = RuntimePaths::resolve_from(
            &installed,
            Some(source),
            Some(explicit.clone()),
            Some(local.clone()),
        )
        .unwrap();
        assert_eq!(paths.data, explicit);
        assert!(!explicit.exists());
        assert!(!local.exists());
        assert!(RuntimePaths::resolve_from(&installed, None, None, None).is_err());
    }

    #[cfg(windows)]
    #[test]
    fn runtime_paths_rejects_unadmitted_windows_data_root_shapes() {
        let fixture = crate::recording::tests::Fixture::new();
        runtime_fixture(&fixture.0, false);

        for path in [
            r"relative-state",
            r"\root-relative",
            r"C:drive-relative",
            r"\\mss-test.invalid\share\data",
            r"\\?\C:\data",
            r"\\.\C:\data",
            r"C:\owned\..\outside",
            r"C:\name:stream\state",
            r"C:\trailing.\state",
            r"C:\trailing \state",
        ] {
            // Resolve only. A refused path is never passed to proof().
            let result =
                RuntimePaths::resolve_from(&fixture.0, None, Some(PathBuf::from(path)), None);
            assert!(result.is_err(), "unadmitted path accepted: {path}");
        }

        assert!(valid_data_root(Path::new(r"Q:\")));
        assert!(valid_data_root(Path::new(r"q:/Пример//./nested")));
        let valid = fixture.0.join(r"new data\.\nested");
        let paths =
            RuntimePaths::resolve_from(&fixture.0, None, Some(valid.clone()), None).unwrap();
        assert_eq!(paths.data, valid);
        assert!(!valid.exists());
    }
}
