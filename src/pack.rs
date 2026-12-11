use std::time::Duration;

use log::error;

use crate::AppState;

/// How often expired archives are removed.
const CLEANUP_INTERVAL: Duration = Duration::from_secs(60 * 60);

/// Periodically remove archives older than the configured maximum age. This
/// runs even if packing is disabled so archives from earlier runs expire.
pub async fn run(state: AppState) -> anyhow::Result<()> {
    loop {
        let packs = state.packs.clone();
        let max_age = state.config.pack.max_age;
        match tokio::task::spawn_blocking(move || packs.cleanup(max_age)).await {
            Ok(Ok(())) => {}
            Ok(Err(e)) => error!("Pack cleanup failed: {e:#}"),
            Err(e) => error!("Pack cleanup panicked: {e}"),
        }
        tokio::time::sleep(CLEANUP_INTERVAL).await;
    }
}
