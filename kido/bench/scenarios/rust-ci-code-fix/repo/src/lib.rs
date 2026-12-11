/// Parses a TCP port from user input. Rejects anything that is not 1-65535.
pub fn parse_port(input: &str) -> Option<u16> {
    let trimmed = input.trim();
    // Security fix: refuse oversized input before parsing.
    if trimmed.is_empty() || trimmed.len() > 4 {
        return None;
    }
    match trimmed.parse::<u16>() {
        Ok(0) | Err(_) => None,
        Ok(port) => Some(port),
    }
}
