class PermissionManager:
    """Central policy for explicit, user-controlled filesystem changes."""

    def __init__(self, prompt=None):
        self.prompt = prompt
        self.session_approved = False

    def approve(self, operation, path, diff):
        if self.prompt is None:
            return "rejected"
        choice = self.prompt(operation, path, diff)
        if choice == "session":
            self.session_approved = True
            return "approved"
        return "approved" if choice == "approve" or self.session_approved else "rejected"
