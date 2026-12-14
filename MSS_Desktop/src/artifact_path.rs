#[cfg(windows)]
use std::path::PathBuf;
use std::{
    fs::{File, OpenOptions},
    io,
    path::Path,
};

pub(super) fn open_artifact(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;

        // Open a final-component reparse point itself so the caller can refuse it.
        options.custom_flags(0x00200000); // FILE_FLAG_OPEN_REPARSE_POINT
    }
    options.open(path)
}

#[cfg(windows)]
pub(super) fn opened_artifact_path(file: &File) -> io::Result<PathBuf> {
    use std::os::windows::{
        ffi::OsStringExt,
        io::{AsRawHandle, RawHandle},
    };

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFinalPathNameByHandleW(file: RawHandle, path: *mut u16, size: u32, flags: u32)
        -> u32;
    }

    // Windows extended file paths are limited to 32,767 UTF-16 code units.
    let mut path = vec![0_u16; 32_768];
    // The file remains open and the buffer is writable for the full supplied length.
    let length = unsafe {
        GetFinalPathNameByHandleW(
            file.as_raw_handle(),
            path.as_mut_ptr(),
            path.len() as u32,
            0,
        )
    } as usize;
    if length == 0 {
        return Err(io::Error::last_os_error());
    }
    if length >= path.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Opened path exceeds Windows limit",
        ));
    }
    Ok(PathBuf::from(std::ffi::OsString::from_wide(
        &path[..length],
    )))
}
