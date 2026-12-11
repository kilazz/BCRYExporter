# ------------------------------------------------------------------------------
# Name:        core/logger.py
# Purpose:     Pipeline for console logging and stdout messages
# ------------------------------------------------------------------------------


MESSAGE_LEVELS = {
    "info": "Info",
    "debug": "Debug",
    "warning": "Warning",
    "error": "Error",
}


def _safe_text(message):
    """Convert any value to text without letting `__str__` break logging."""
    try:
        return str(message)
    except BaseException:  # noqa: BLE001 - logging must not mask the original error
        try:
            return repr(message)
        except BaseException:  # noqa: BLE001 - logging must not mask the original error
            return "<unprintable value>"


class OutPipe:
    """Formats and prints messages to the console based on level classification."""

    def pump(self, message, message_type="info", newline=False):
        if newline:
            print()

        text = _safe_text(message)
        level = message_type.strip().casefold() if isinstance(message_type, str) else ""
        label = MESSAGE_LEVELS.get(level)
        if label is None:
            # Logging must not replace an in-flight operation error.
            print(f"[Warning] BCry: No such message type {message_type!r}; {text}")
            return
        print(f"[{label}] BCry: {text}")


# Instantiate the logger locally for direct internal module use
op = OutPipe()


def bcPrint(msg, message_type="info", newline=False):
    """Primary logging function used globally across modules."""
    op.pump(msg, message_type, newline)
