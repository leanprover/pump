use axum::{
    body::Body,
    extract::{Path, Request, State},
    http::{
        HeaderValue,
        header::{CONTENT_DISPOSITION, CONTENT_TYPE, X_CONTENT_TYPE_OPTIONS},
    },
    response::{IntoResponse, Response},
};
use tower::ServiceExt;
use tower_http::services::ServeFile;

use crate::{AppState, server::api::Error};

const MIME: &str = "application/gzip";

/// Serve the archive created by `lake pack` with a sha256, if it exists.
///
/// Archives are always served as gzip downloads, never displayed inline, so
/// their content can't be used to serve arbitrary files from pump's origin.
pub async fn get_by_sha256(
    State(state): State<AppState>,
    Path(sha256): Path<String>,
    request: Request<Body>,
) -> Result<Response, Error> {
    // The hash is validated by the store, so it is safe to use in the header.
    let path = state.packs.get(&sha256).ok_or(Error::NotFound)?;

    let service = ServeFile::new_with_mime(path, &MIME.parse().unwrap());
    let response = service
        .oneshot(request)
        .await
        .map_err(anyhow::Error::from)?;
    let mut response = response.into_response();

    let headers = response.headers_mut();
    headers.insert(CONTENT_TYPE, HeaderValue::from_static(MIME));
    headers.insert(X_CONTENT_TYPE_OPTIONS, HeaderValue::from_static("nosniff"));
    let disposition = format!("attachment; filename=\"{sha256}.tgz\"");
    headers.insert(
        CONTENT_DISPOSITION,
        HeaderValue::try_from(disposition).unwrap(),
    );

    Ok(response)
}
