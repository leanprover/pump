use std::collections::{BTreeMap, HashMap};

use jiff::Timestamp;
use serde::Serialize;
use serde_json::Value;

use crate::data::{AppVersion, JobInput, Line, OutputVersion};

#[derive(Debug, Clone, Serialize)]
pub struct Batch {
    pub id: String,

    /// When the batch was created.
    pub created: Timestamp,

    /// Whether the batch is still active or has stopped.
    ///
    /// Once stopped, a batch will no longer cause any jobs to be queued or
    /// executed, though already running jobs may still complete. A batch stops
    /// once all job queries have been fulfilled, or when canceled manually.
    pub running: bool,

    /// The URL to which a POST request is sent when the batch stops running.
    ///
    /// If the POST is unsuccessful, it will be retried a limited number of
    /// times.
    ///
    /// Always `None` when the batch is retrieved without authentication.
    pub callback_url: Option<String>,

    /// Additional headers sent with the callback request.
    ///
    /// Always empty when the batch is retrieved without authentication.
    pub callback_headers: BTreeMap<String, String>,

    /// Whether the callback should receive the compact representation.
    ///
    /// Always false when the batch is retrieved without authentication.
    pub callback_compact: bool,

    /// Status of all jobs, by their job id.
    ///
    /// Job results that don't match their respective query criteria are not
    /// included in this field and instead the queued job's status is used.
    /// However, these job results may still be present in the job store and
    /// returned when queried directly. Thus, some clients may want to retrieve
    /// only jobs from this field whose status indicates they're finished.
    ///
    /// Omitted in the compact representation.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub jobs: Option<HashMap<String, JobStatus>>,

    /// Ids of jobs not yet started, or not yet started recently enough. Only
    /// present in the compact representation.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub job_ids_queued: Option<Vec<String>>,
    /// Ids of jobs currently being executed. Only present in the compact
    /// representation.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub job_ids_started: Option<Vec<String>>,
    /// Ids of jobs with a result satisfying the batch's query. Only present in
    /// the compact representation.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub job_ids_finished: Option<Vec<String>>,
}

impl Batch {
    /// Switch to the compact representation, where `jobs` is replaced by the
    /// sorted `job_ids_*` lists. Does nothing if already compact.
    pub fn compact(&mut self) {
        let Some(jobs) = self.jobs.take() else {
            return;
        };

        let mut queued = vec![];
        let mut started = vec![];
        let mut finished = vec![];
        for (id, job) in jobs {
            if job.finished.is_some() {
                finished.push(id);
            } else if job.started.is_some() {
                started.push(id);
            } else {
                queued.push(id);
            }
        }
        queued.sort_unstable();
        started.sort_unstable();
        finished.sort_unstable();

        self.job_ids_queued = Some(queued);
        self.job_ids_started = Some(started);
        self.job_ids_finished = Some(finished);
    }
}

/// A short overview of a batch.
#[derive(Debug, Clone, Serialize)]
pub struct BatchSummary {
    pub id: String,

    /// When the batch was created.
    pub created: Timestamp,

    /// Number of jobs in the batch.
    pub jobs: usize,
    /// Number of jobs not yet started, or not yet started recently enough.
    pub jobs_queued: usize,
    /// Number of jobs currently being executed.
    pub jobs_running: usize,
    /// Number of jobs with a result satisfying the batch's query.
    pub jobs_finished: usize,
}

impl BatchSummary {
    pub fn new(mut batch: Batch) -> Self {
        batch.compact();
        let jobs_queued = batch.job_ids_queued.map(|it| it.len()).unwrap_or(0);
        let jobs_running = batch.job_ids_started.map(|it| it.len()).unwrap_or(0);
        let jobs_finished = batch.job_ids_finished.map(|it| it.len()).unwrap_or(0);
        Self {
            id: batch.id,
            created: batch.created,
            jobs: jobs_queued + jobs_running + jobs_finished,
            jobs_queued,
            jobs_running,
            jobs_finished,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct JobStatus {
    pub id: String,
    pub input: JobInput,

    pub queued: Option<Timestamp>,
    pub started: Option<Timestamp>,
    pub finished: Option<Timestamp>,
}

#[derive(Debug, Clone, Serialize)]
pub struct JobResult {
    pub id: String,
    pub input: JobInput,
    pub output: Option<Value>,

    pub version: OutputVersion,
    pub app_version: AppVersion,

    pub queued: Timestamp,
    pub started: Timestamp,
    pub finished: Timestamp,

    pub exit_code: i32,
    pub log: Option<Vec<Line>>,
}

/// An in-progress run, including its log so far.
#[derive(Debug, Clone, Serialize)]
pub struct Run {
    pub id: String,
    pub input: JobInput,

    pub queued: Timestamp,
    pub started: Timestamp,

    /// Index of the first line in `log`.
    pub from: usize,
    pub log: Vec<Line>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compact_batch_shape() {
        let mut batch = Batch {
            id: "b".to_string(),
            created: Timestamp::UNIX_EPOCH,
            running: false,
            callback_url: None,
            callback_headers: BTreeMap::new(),
            callback_compact: true,
            jobs: Some(HashMap::new()),
            job_ids_queued: None,
            job_ids_started: None,
            job_ids_finished: None,
        };
        batch.compact();
        assert_eq!(
            serde_json::to_value(&batch).unwrap(),
            serde_json::json!({
                "id": "b",
                "created": "1970-01-01T00:00:00Z",
                "running": false,
                "callback_url": null,
                "callback_headers": {},
                "callback_compact": true,
                "job_ids_queued": [],
                "job_ids_started": [],
                "job_ids_finished": [],
            })
        );
    }
}
