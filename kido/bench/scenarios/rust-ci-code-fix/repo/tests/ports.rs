use ports::parse_port;

#[test]
fn accepts_highest_port() {
    assert_eq!(parse_port("65535"), Some(65535));
}

#[test]
fn rejects_oversized_input() {
    assert_eq!(parse_port("123456789"), None);
    assert_eq!(parse_port("0"), None);
}
