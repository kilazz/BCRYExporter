# ------------------------------------------------------------------------------
# Name:        core/logger.py
# Purpose:     Pipeline for console logging and stdout messages
# ------------------------------------------------------------------------------


class OutPipe:
    """Formats and prints messages to the console based on level classification."""

    def pump(self, message, message_type="info", newline=False):
        if newline:
            print()

        if message_type == "info":
            print(f"[Info] BCry: {message}")

        elif message_type == "debug":
            print(f"[Debug] BCry: {message}")

        elif message_type == "warning":
            print(f"[Warning] BCry: {message}")

        elif message_type == "error":
            print(f"[Error] BCry: {message}")

        else:
            # Logging must not replace an in-flight operation error.
            print(f"[Warning] BCry: No such message type {message_type!r}; {message}")


# Instantiate the logger locally for direct internal module use
op = OutPipe()


def bcPrint(msg, message_type="info", newline=False):
    """Primary logging function used globally across modules."""
    op.pump(msg, message_type, newline)
