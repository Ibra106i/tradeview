use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};

/// Matches the two envelopes the existing client understands:
/// `{"detail":{"code","message"}}` for request/route errors and
/// `{"error":{"code","message"}}` for upstream failures.
#[derive(Debug, Clone, Copy)]
pub enum Envelope {
    Detail,
    /// Global-handler shape (`{"error": {...}}`) used by Python for upstream
    /// failures raised outside a route. Kept for contract parity.
    #[allow(dead_code)]
    Error,
}

#[derive(Debug)]
pub struct ApiError {
    pub status: StatusCode,
    pub envelope: Envelope,
    pub code: String,
    pub message: String,
}

impl ApiError {
    pub fn new(
        status: StatusCode,
        envelope: Envelope,
        code: &str,
        message: impl Into<String>,
    ) -> Self {
        Self {
            status,
            envelope,
            code: code.to_string(),
            message: message.into(),
        }
    }

    pub fn bad_request(code: &str, message: impl Into<String>) -> Self {
        Self::new(StatusCode::BAD_REQUEST, Envelope::Detail, code, message)
    }

    pub fn validation(message: impl Into<String>) -> Self {
        Self::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            Envelope::Detail,
            "validation_error",
            message,
        )
    }

    pub fn not_found(code: &str, message: impl Into<String>) -> Self {
        Self::new(StatusCode::NOT_FOUND, Envelope::Detail, code, message)
    }

    pub fn conflict(code: &str, message: impl Into<String>) -> Self {
        Self::new(StatusCode::CONFLICT, Envelope::Detail, code, message)
    }

    pub fn internal(message: impl Into<String>) -> Self {
        Self::new(
            StatusCode::INTERNAL_SERVER_ERROR,
            Envelope::Detail,
            "internal_error",
            message,
        )
    }

    pub fn body(&self) -> Value {
        let inner = json!({ "code": self.code, "message": self.message });
        match self.envelope {
            Envelope::Detail => json!({ "detail": inner }),
            Envelope::Error => json!({ "error": inner }),
        }
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.status, Json(self.body())).into_response()
    }
}

impl From<rusqlite::Error> for ApiError {
    fn from(error: rusqlite::Error) -> Self {
        tracing::error!(error = %error, "sqlite error");
        Self::internal("state database error")
    }
}
