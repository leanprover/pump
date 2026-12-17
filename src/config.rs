use std::{
    collections::HashMap,
    fs,
    io::ErrorKind,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

use anyhow::{Context, anyhow, bail};
use jiff::SignedDuration;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::data::{AppVersion, OutputVersion};

pub struct Server {
    pub address: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FServer {
    pub address: Option<String>,
}

impl Default for FServer {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

pub struct Impeller {
    pub cmd: String,
    pub args: Vec<String>,
    pub args_analyze_global: Vec<String>,
    pub args_analyze_version: Vec<String>,
    pub args_build_version: Vec<String>,
    pub version: AppVersion,
    pub version_analyze_global: OutputVersion,
    pub version_analyze_version: OutputVersion,
    pub version_build_version: OutputVersion,

    /// Maximum size of a run's log in bytes.
    ///
    /// Further output is skipped. This size includes an estimation of pump's
    /// per-line overhead.
    pub max_log_bytes: usize,
    /// Maximum size of impeller's output file in bytes. Larger outputs are
    /// discarded, making the run fail.
    pub max_output_bytes: u64,

    /// Per-step timeouts for build-version, passed to impeller as
    /// `--<step>-timeout`. Steps without a timeout may run indefinitely.
    pub update_timeout: Option<Duration>,
    pub build_timeout: Option<Duration>,
    pub pack_timeout: Option<Duration>,
    pub test_timeout: Option<Duration>,
    pub lint_timeout: Option<Duration>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FImpeller {
    pub cmd: Option<String>,

    #[serde(default)]
    pub args: Vec<String>,

    #[serde(default)]
    pub args_analyze_global: Vec<String>,

    #[serde(default)]
    pub args_analyze_version: Vec<String>,

    #[serde(default)]
    pub args_build_version: Vec<String>,

    pub max_log_bytes: Option<usize>,

    pub max_output_bytes: Option<u64>,

    pub update_timeout: Option<SignedDuration>,
    pub build_timeout: Option<SignedDuration>,
    pub pack_timeout: Option<SignedDuration>,
    pub test_timeout: Option<SignedDuration>,
    pub lint_timeout: Option<SignedDuration>,
}

impl Default for FImpeller {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

pub struct Queue {
    pub threads_total: usize,
    pub threads_build_version: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FQueue {
    pub threads_total: Option<usize>,
    pub threads_build_version: Option<usize>,
}

impl Default for FQueue {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

pub struct Pack {
    /// Whether build-version jobs run `lake pack` after a successful build.
    pub enabled: bool,
    /// How long archives are kept after their creation.
    pub max_age: Duration,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FPack {
    pub enabled: Option<bool>,
    pub max_age: Option<SignedDuration>,
}

impl Default for FPack {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

pub struct Callback {
    /// How often a callback is tried before giving up.
    pub max_tries: u32,
    /// Minimum delay between retries.
    pub retry_delay: Duration,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FCallback {
    pub max_tries: Option<u32>,
    pub retry_delay: Option<SignedDuration>,
}

impl Default for FCallback {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FClient {
    pub password: Option<String>,
    pub password_file: Option<PathBuf>,
}

impl Default for FClient {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfigFile {
    #[serde(default)]
    pub server: FServer,

    #[serde(default)]
    pub impeller: FImpeller,

    #[serde(default)]
    pub queue: FQueue,

    #[serde(default)]
    pub pack: FPack,

    #[serde(default)]
    pub callback: FCallback,

    #[serde(default)]
    pub clients: HashMap<String, FClient>,
}

impl Default for ConfigFile {
    fn default() -> Self {
        serde_json::from_value(Value::Object(Map::new())).unwrap()
    }
}

impl ConfigFile {
    pub fn load(path: &Path) -> anyhow::Result<Self> {
        let text = match fs::read_to_string(path) {
            Ok(text) => text,
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(Self::default()),
            Err(e) => Err(e).with_context(|| format!("failed to read {}", path.display()))?,
        };
        let config =
            toml::from_str(&text).with_context(|| format!("failed to parse {}", path.display()))?;
        Ok(config)
    }

    fn get_app_version(cmd: &str) -> anyhow::Result<AppVersion> {
        let out = Command::new(cmd).arg("--version").output()?;
        let out = String::from_utf8(out.stdout)?;
        out.trim().parse().map_err(|it| anyhow!("{it}"))
    }

    fn get_output_version(cmd: &str, subcmd: &str) -> anyhow::Result<OutputVersion> {
        let out = Command::new(cmd).arg(subcmd).arg("--version").output()?;
        let out = String::from_utf8(out.stdout)?;
        out.trim().parse().map_err(|it| anyhow!("{it}"))
    }

    fn timeout(name: &str, timeout: Option<SignedDuration>) -> anyhow::Result<Option<Duration>> {
        timeout
            .map(|d| {
                Duration::try_from(d)
                    .ok()
                    .filter(|d| !d.is_zero())
                    .ok_or_else(|| anyhow!("impeller.{name} must be positive"))
            })
            .transpose()
    }

    pub fn resolve(self) -> anyhow::Result<Config> {
        let server = Server {
            address: self
                .server
                .address
                .unwrap_or_else(|| "[::]:5800".to_string()),
        };

        let impeller_cmd = self.impeller.cmd.unwrap_or_else(|| "impeller".to_string());
        let impeller = Impeller {
            cmd: impeller_cmd.clone(),
            args: self.impeller.args,
            args_analyze_global: self.impeller.args_analyze_global,
            args_analyze_version: self.impeller.args_analyze_version,
            args_build_version: self.impeller.args_build_version,
            version: Self::get_app_version(&impeller_cmd)?,
            version_analyze_global: Self::get_output_version(&impeller_cmd, "analyze-global")?,
            version_analyze_version: Self::get_output_version(&impeller_cmd, "analyze-version")?,
            version_build_version: Self::get_output_version(&impeller_cmd, "build-version")?,
            max_log_bytes: self.impeller.max_log_bytes.unwrap_or(16 * 1024 * 1024), // 16 MiB
            max_output_bytes: self.impeller.max_output_bytes.unwrap_or(1024 * 1024), // 1 MiB
            update_timeout: Self::timeout("update_timeout", self.impeller.update_timeout)?,
            build_timeout: Self::timeout("build_timeout", self.impeller.build_timeout)?,
            pack_timeout: Self::timeout("pack_timeout", self.impeller.pack_timeout)?,
            test_timeout: Self::timeout("test_timeout", self.impeller.test_timeout)?,
            lint_timeout: Self::timeout("lint_timeout", self.impeller.lint_timeout)?,
        };

        let queue = Queue {
            threads_total: self.queue.threads_total.unwrap_or_else(num_cpus::get),
            threads_build_version: self.queue.threads_build_version.unwrap_or(8),
        };

        let pack = Pack {
            enabled: self.pack.enabled.unwrap_or(false),
            max_age: match self.pack.max_age {
                Some(d) => d
                    .try_into()
                    .map_err(|_| anyhow!("pack.max_age must not be negative"))?,
                None => Duration::from_secs(7 * 24 * 60 * 60), // One week
            },
        };

        let callback = Callback {
            max_tries: self.callback.max_tries.unwrap_or(7),
            retry_delay: match self.callback.retry_delay {
                Some(d) => d
                    .try_into()
                    .map_err(|_| anyhow!("callback.retry_delay must not be negative"))?,
                None => Duration::from_secs(10),
            },
        };

        let mut clients_by_token = HashMap::new();
        for (username, client) in self.clients {
            let password = match (client.password, client.password_file) {
                (Some(password), None) => password,
                (None, Some(path)) => fs::read_to_string(&path)
                    .with_context(|| format!("failed to read {}", path.display()))?
                    .trim_end_matches('\n')
                    .to_string(),
                _ => bail!("client {username:?} needs exactly one of password, password_file"),
            };
            if let Some(other) = clients_by_token.insert(password, username.clone()) {
                bail!("clients {other:?} and {username:?} have the same password");
            }
        }

        Ok(Config {
            server,
            impeller,
            queue,
            pack,
            callback,
            clients_by_token,
        })
    }
}

pub struct Config {
    pub server: Server,
    pub impeller: Impeller,
    pub queue: Queue,
    pub pack: Pack,
    pub callback: Callback,
    /// Client names by their password, which acts as an auth token.
    pub clients_by_token: HashMap<String, String>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pack_max_age() {
        let config: ConfigFile = toml::from_str("[pack]\nmax_age = \"168h\"").unwrap();
        assert_eq!(config.pack.max_age.unwrap().as_secs(), 7 * 24 * 3600);
    }

    #[test]
    fn impeller_timeouts() {
        let config: ConfigFile = toml::from_str("[impeller]\nbuild_timeout = \"2h\"").unwrap();
        let build = ConfigFile::timeout("build_timeout", config.impeller.build_timeout).unwrap();
        assert_eq!(build, Some(Duration::from_secs(2 * 3600)));
        let test = ConfigFile::timeout("test_timeout", config.impeller.test_timeout).unwrap();
        assert_eq!(test, None);
        assert!(ConfigFile::timeout("x", Some(SignedDuration::ZERO)).is_err());
        assert!(ConfigFile::timeout("x", Some(SignedDuration::from_secs(-1))).is_err());
    }
}
