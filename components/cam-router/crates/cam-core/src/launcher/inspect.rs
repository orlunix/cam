//! Read-only allocation/project discovery. Never probe transports, save a
//! project, resolve a tool executable or prepare a launch artifact here.
use super::{lsf, scripts, Programs};
use crate::{info, process, runtime::Runtime, Result};
use serde_json::{json, Value};
use std::{collections::BTreeSet, path::Path};

pub async fn inspect(
    runtime: &Runtime,
    programs: &Programs,
    workdir: &Path,
    tool: &str,
) -> Result<Value> {
    let user = lsf::current_user(&runtime.env, workdir).await;
    inspect_for_user(
        runtime,
        programs,
        workdir,
        tool,
        user.as_deref(),
        &info::hostname()?,
    )
    .await
}

/// Explicit account/host inputs support deterministic LSF verification tests.
pub async fn inspect_for_user(
    runtime: &Runtime,
    programs: &Programs,
    workdir: &Path,
    tool: &str,
    user: Option<&str>,
    host: &str,
) -> Result<Value> {
    process::check_cancelled()?;
    let mut allocation = match user {
        Some(user) => lsf::detect_current(programs, &runtime.env, host, user, workdir).await,
        None => None,
    };
    let (mut project, mut project_status) = (String::new(), "unavailable");
    if let Some(nv) = &programs.project_wrapper {
        match lsf::resolve_project(nv, &runtime.env, workdir).await {
            Ok((name, false)) => {
                project = name;
                project_status = "verified";
            }
            _ => project_status = "not resolved; project setup may be required on use qsub",
        }
    }
    let (jobs, query_status) = match user {
        Some(user) => {
            lsf::query_jobs(
                programs,
                &runtime.env,
                workdir,
                tool,
                &project,
                user,
                &mut |_| {},
            )
            .await?
        }
        None => (Vec::new(), "bjobs unavailable"),
    };
    let require = lsf::requires_runtime(&runtime.env);
    let mut eligible = Vec::new();
    let mut skipped = Vec::new();
    let hosts = jobs.iter().map(|j| j.host.clone()).collect::<BTreeSet<_>>();
    for job in jobs {
        let row = json!({"job_id":job.job_id,"host":job.host,"project":job.project,
            "virtual_queue":job.virtual_queue,"application":job.application});
        if require && lsf::legacy_container(&job.application) {
            skipped.push(row);
        } else {
            eligible.push(row);
        }
    }
    if require {
        if let Some(current) = &allocation {
            if lsf::legacy_container(&current.application)
                || !scripts::verify_environment(&runtime.env, workdir).await
            {
                allocation = None;
            }
        }
    }
    let mut current = json!(allocation);
    // The reference omits an absent application from current-allocation data.
    if current["application"] == "" {
        current.as_object_mut().unwrap().remove("application");
    }
    Ok(json!({
        "self":{"status":if allocation.is_some(){"verified"}else{"unavailable"},"allocation":current},
        "battach":{"status":if programs.battach.is_some()&&!eligible.is_empty(){"eligible"}else{"unavailable"},
            "jobs":eligible,"query_status":query_status,"skipped_jobs":skipped,"probe":"not checked"},
        "ssh":{"status":if programs.ssh.is_some()&&!hosts.is_empty(){"not checked"}else{"unavailable"},"hosts":hosts},
        "qsub":{"status":if programs.qsub.is_some()&&runtime.env.get_str("CAMC_LSF_QUEUE").is_some(){"available"}else{"unavailable"},
            "queue":runtime.env.get_str("CAMC_LSF_QUEUE").unwrap_or(""),"service_class":runtime.env.get_str("CAMC_LSF_SERVICE_CLASS").unwrap_or(""),"environment":if require {"configured target runtime"} else {"portable"},
            "project":project,"project_status":project_status},
        "local":{"status":"not checked","explicit_only":true}
    }))
}
