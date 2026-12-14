use axum::{
    extract::{FromRequestParts, OptionalFromRequestParts},
    http::{HeaderValue, StatusCode, header, request::Parts},
    response::{IntoResponse, Response},
};
use axum_extra::headers::{Authorization, HeaderMapExt, authorization::Basic};

use crate::AppState;

/// A client that authenticated via HTTP basic auth against the `clients`
/// section of the config. The username is ignored and the password is treated
/// as an auth token that identifies the client.
pub struct AuthedClient {
    pub name: String,
}

pub struct Unauthorized;

impl IntoResponse for Unauthorized {
    fn into_response(self) -> Response {
        (
            StatusCode::UNAUTHORIZED,
            [(header::WWW_AUTHENTICATE, HeaderValue::from_static("Basic"))],
        )
            .into_response()
    }
}

impl FromRequestParts<AppState> for AuthedClient {
    type Rejection = Unauthorized;

    async fn from_request_parts(
        parts: &mut Parts,
        state: &AppState,
    ) -> Result<Self, Self::Rejection> {
        let auth = parts
            .headers
            .typed_get::<Authorization<Basic>>()
            .ok_or(Unauthorized)?;
        authenticate(state, &auth)
    }
}

/// Anonymous if there are no credentials, but rejects invalid credentials.
impl OptionalFromRequestParts<AppState> for AuthedClient {
    type Rejection = Unauthorized;

    async fn from_request_parts(
        parts: &mut Parts,
        state: &AppState,
    ) -> Result<Option<Self>, Self::Rejection> {
        match parts.headers.typed_get::<Authorization<Basic>>() {
            None => Ok(None),
            Some(auth) => authenticate(state, &auth).map(Some),
        }
    }
}

fn authenticate(
    state: &AppState,
    auth: &Authorization<Basic>,
) -> Result<AuthedClient, Unauthorized> {
    let name = state
        .config
        .clients_by_token
        .get(auth.password())
        .ok_or(Unauthorized)?;

    Ok(AuthedClient { name: name.clone() })
}
