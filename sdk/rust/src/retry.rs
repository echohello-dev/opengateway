use crate::errors::{GatewayError, OpenGatewayError};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Clone, Debug)]
pub struct RetryPolicy {
    pub max_attempts: usize,
    pub base_delay_ms: f64,
    pub max_delay_ms: f64,
    pub jitter: f64,
    pub max_elapsed_ms: f64,
}

impl Default for RetryPolicy {
    fn default() -> Self {
        Self {
            max_attempts: 3,
            base_delay_ms: 250.0,
            max_delay_ms: 8000.0,
            jitter: 0.25,
            max_elapsed_ms: 30000.0,
        }
    }
}

impl RetryPolicy {
    pub fn validate(&self) -> Result<(), OpenGatewayError> {
        if self.max_attempts < 1 {
            return Err(OpenGatewayError::InvalidInput(
                "max_attempts must be >= 1".to_string(),
            ));
        }
        if self.base_delay_ms < 0.0 || self.max_delay_ms < 0.0 {
            return Err(OpenGatewayError::InvalidInput(
                "delays must be >= 0".to_string(),
            ));
        }
        if !(0.0..=1.0).contains(&self.jitter) {
            return Err(OpenGatewayError::InvalidInput(
                "jitter must be between 0 and 1".to_string(),
            ));
        }
        if self.max_elapsed_ms < 0.0 {
            return Err(OpenGatewayError::InvalidInput(
                "max_elapsed_ms must be >= 0".to_string(),
            ));
        }
        Ok(())
    }

    /// Delay before retry number `attempt` (1 = after first failure).
    /// Retry-After is honoured verbatim; otherwise exponential backoff with
    /// +/- jitter, capped at max_delay_ms.
    pub fn compute_delay_ms(
        &self,
        attempt: usize,
        retry_after_seconds: Option<f64>,
        random: Option<f64>,
    ) -> f64 {
        if let Some(retry_after) = retry_after_seconds {
            return (retry_after * 1000.0).max(0.0);
        }
        let raw = self
            .max_delay_ms
            .min(self.base_delay_ms * 2f64.powi((attempt.saturating_sub(1)) as i32));
        let sample = random.unwrap_or_else(default_random);
        let factor = 1.0 + self.jitter * (sample * 2.0 - 1.0);
        (raw * factor).clamp(0.0, self.max_delay_ms)
    }
}

pub fn default_random() -> f64 {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    (nanos as f64) / 1_000_000_000.0
}

pub fn should_retry_error(error: &GatewayError) -> bool {
    error.retryable
}
