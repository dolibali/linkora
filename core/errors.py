class LaunchIssue(RuntimeError):
    def __init__(self, stage, reason, action, *, selection=None):
        super().__init__(reason)
        self.stage, self.action = stage, action
        self.selection = selection

    def result(self):
        return {"status": "rejected", "stage": self.stage, "reason": str(self),
                "delivery": "not_sent", "action": self.action,
                **({"selection": self.selection} if self.selection else {})}
