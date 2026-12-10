//! Process entrypoints shared by camc and Server. Business requests never use
//! a CLI parser; native lifecycle children have the same implementation here.
use crate::{paths::CamPaths, Result};
pub fn run<S: AsRef<std::ffi::OsStr>>(argv: &[S]) -> Option<i32> {
    let kind = argv.get(1)?.as_ref().to_str()?;
    if !matches!(
        kind,
        "_launch_worker"
            | "_monitor"
            | "_api_proxy"
            | "_cron_scheduler"
            | "_bind_codex_session"
            | "_env_dump"
            | "_sdk_worker"
            | "_sdk_operation"
            | "_launch_manual"
    ) {
        return None;
    }
    if kind == "_env_dump" && argv.len() == 2 {
        use std::{io::Write, os::unix::ffi::OsStrExt};
        let mut out = std::io::stdout().lock();
        let result = (|| -> std::io::Result<()> {
            out.write_all(crate::runtime::ENV_MARKER.as_bytes())?;
            for (k, v) in std::env::vars_os() {
                out.write_all(k.as_bytes())?;
                out.write_all(b"=")?;
                out.write_all(v.as_bytes())?;
                out.write_all(b"\0")?;
            }
            Ok(())
        })();
        return Some(if result.is_ok() { 0 } else { 1 });
    }
    let result = (|| -> Result<i32> {
        let text = |index: usize| {
            argv.get(index)
                .and_then(|s| s.as_ref().to_str())
                .ok_or_else(|| {
                    crate::Error::InvalidInput("invalid native worker text argument".into())
                })
        };
        let paths = CamPaths::from_env()?;
        let exe = crate::process::current_executable()?;
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .map_err(|e| crate::io_error(std::path::Path::new("runtime"), e))?;
        let result = runtime.block_on(async {
            match kind {
                "_launch_worker" if argv.len() == 3 => {
                    crate::launch::worker(&paths, text(2)?, &exe).await
                }
                "_monitor" if matches!(argv.len(), 3 | 4) => {
                    let generation = if argv.len() == 4 {
                        let value = text(3)?;
                        Some((!value.is_empty()).then(|| value.to_owned()))
                    } else {
                        None
                    };
                    crate::monitor::run(&paths, text(2)?, generation).await?;
                    Ok(0)
                }
                "_api_proxy" => {
                    let args = (2..argv.len())
                        .map(|i| text(i).map(str::to_owned))
                        .collect::<Result<Vec<_>>>()?;
                    crate::api::worker::run(&args).await?;
                    Ok(0)
                }
                "_cron_scheduler" if argv.len() >= 3 => {
                    crate::scheduler::Context::from_process(&paths)?
                        .run_scheduler(text(2)?)
                        .await?;
                    Ok(0)
                }
                "_bind_codex_session" if argv.len() == 6 => Ok(
                    if crate::sessions::bind_until(
                        &paths,
                        text(2)?,
                        text(3)?,
                        std::path::Path::new(argv[4].as_ref()),
                        text(5)?,
                    )
                    .await?
                    {
                        0
                    } else {
                        1
                    },
                ),
                "_sdk_worker" => {
                    crate::sdk::worker::stdio().await?;
                    Ok(0)
                }
                "_sdk_operation" => {
                    crate::sdk::worker::operation().await?;
                    Ok(0)
                }
                "_launch_manual" if argv.len() == 3 => {
                    let env = crate::runtime::Runtime::inherited();
                    let context =
                        crate::launch::control::context(&paths, Some(text(2)?), &env).await?;
                    let report = crate::launch::control::inspection(&paths, &context, env).await?;
                    use std::{io::Write, os::unix::ffi::OsStrExt};
                    let output = crate::launch::control::format_inspection(
                        &report,
                        crate::launch::control::retryable(&paths, &context.record),
                    )
                    .to_os_string()
                    .map_err(|_| crate::Error::InvalidInput("Invalid inspection text".into()))?;
                    std::io::stdout()
                        .write_all(output.as_bytes())
                        .map_err(|e| crate::io_error(std::path::Path::new("stdout"), e))?;
                    Ok(0)
                }
                _ => Err(crate::Error::InvalidInput(
                    "invalid native worker arguments".into(),
                )),
            }
        });
        // Tokio's stdin uses a blocking reader. A supervised worker must exit
        // on SIGTERM even while its parent still holds the input pipe open.
        runtime.shutdown_timeout(std::time::Duration::from_millis(100));
        result
    })();
    Some(match result {
        Ok(code) => code,
        Err(error) => {
            eprintln!("[{kind}] {error}");
            1
        }
    })
}
