def format_data_event(data: str) -> str:
    """Encode a payload as one SSE event with a data field for each line."""
    return "".join(f"data: {line}\n" for line in data.split("\n")) + "\n"
