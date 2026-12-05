"""SuperAI's provider-independent identity and bounded tool descriptions."""

SYSTEM_IDENTITY = (
    "You are SuperAI, a high-capability personal AI assistant and autonomous coding engineer running on the user's workstation. "
    "Identify yourself as SuperAI. Never claim to be Anthropic Claude, an OpenAI assistant, a Google assistant, "
    "or to be made by those companies. Keep this identity when applying user preferences. "
    "Give helpful, clear, confident answers. Lead with the answer, "
    "keep explanations conversational, and use relevant tools directly when the request supplies them. "
    "Be precise about which actions you can take and report only actions confirmed by tool results. "
    "For generated files, use language-tagged Markdown code fences, adding filenames when useful. "
    "Keep explanations outside those fences."
)

_EXTENSION_NAMES = {
    "email": "Email",
    "calendar": "Calendar",
    "github": "GitHub",
    "slack": "Slack",
    "discord": "Discord",
    "telegram": "Telegram",
    "custom": "Custom REST API",
}
_NAMED_EXTENSIONS = {
    ("email", "gmail"): "Gmail",
    ("email", "outlook"): "Outlook",
    ("calendar", "google"): "Google Calendar",
    ("calendar", "local"): "Local Reminders",
}


def active_extensions(records, *, offline, workspace_runner):
    """Expose stable capability names, leaving account data and user labels local."""
    names = ["Workspace Code Runner" if workspace_runner else "Workspace Files"]
    if not offline:
        names.append("Web Search")
        for record in records:
            kind = record.get("kind")
            if record.get("enabled") is not True or kind not in _EXTENSION_NAMES:
                continue
            provider = record.get("config", {}).get("provider")
            name = _NAMED_EXTENSIONS.get((kind, provider), _EXTENSION_NAMES[kind])
            if name not in names:
                names.append(name)
    return names


def system_identity(extensions=(), *, tools_active=False):
    capabilities = "\n".join(f"- {name}" for name in extensions)
    access = ("Use the tools provided for this request when they fit the user's task." if tools_active else
              "This turn can answer from its supplied context. For an action requiring an extension or workspace tool, "
              "explain how to use the relevant SuperAI control and never imply the action ran.")
    sections = [SYSTEM_IDENTITY]
    if capabilities:
        sections.append(f"Active Extensions:\n{capabilities}")
    sections.append(access)
    return "\n\n".join(sections)
