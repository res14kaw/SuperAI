# SuperAI

SuperAI is a Windows 11 workstation with local Ollama and optional cloud compute. Its FastAPI server listens at `127.0.0.1:8000`, Ollama listens at `127.0.0.1:11434`, and the desktop shortcut opens a dedicated Edge or Chrome app window. Python 3.11 or later is required. Local chat, offline voice, and public search require no API key. Connected services use the credentials and permissions you provide.

## Launch

The unified Windows installation lives at `C:\SuperAI`. Open **SuperAI** from its Desktop shortcut. The launcher opens the authenticated Edge app window and uses the existing local Ollama service.

Double-click the **SuperAI** desktop shortcut or `start_superai.bat`. The first run creates `.venv`, installs the pinned Python dependencies, and creates the shortcut. It opens the app and continues setup in the launcher window. When needed, it installs Ollama via Winget, starts its server, pulls `qwen2.5-coder:7b` if the local model library is empty, and installs an offline English dictation model. These downloads require internet access. The default coding model is about 4.7 GB. **Models** shows installation progress, installed models, and a form for downloading additional models. If the registry connection drops, setup can save the model in smaller ranges and resume them the next time SuperAI starts.

Run `start_superai.bat --no-browser` to start the services without opening a window. If you have already installed the Python dependencies and want to start only the local UI, use `start_superai.bat --ui-only`. Double-click `repair_superai.bat` to repair the environment and start the app. The repair keeps the existing conversation database, workspace, and connection vault. Check `server.log` and `ollama.log` under `%LOCALAPPDATA%\SuperAI` if a service fails to open.

Press **Ctrl+Shift+Space** to bring SuperAI forward from another Windows app. The desktop shortcut also carries that hotkey. Use `start_superai.bat --alt-space` to enable **Alt+Space** as a second shortcut, or `--no-alt-space` to disable it.

Open this folder in Visual Studio Code and press **F5** with the **SuperAI Desktop** configuration to debug the local backend and open an authenticated app window. The launcher creates a fresh one-time credential and uses the loopback port. If an unrelated program owns port 8000, startup reports the conflict.

The launcher uses a one-time authorization link to open an authenticated desktop session. The browser holds the session in a Strict, HttpOnly cookie. Open the desktop shortcut again if you see the locked page. API and WebSocket requests require a valid session and a loopback host. On this machine the boundary assumes a trusted Windows account and browser profile. Administrators and programs running with that account’s file or process permissions can access those resources.

## Use the workspace

- Use **Settings** to choose a model, adjust temperature and context, and edit the system prompt. The default context is 8,192 tokens and the maximum is 16,384. SuperAI estimates allocations before inference, caps the model estimate at 9 GB, and can shorten the effective context of a response to fit available Windows RAM. Its managed Ollama process allows one loaded model and one request at a time. The model manager shows reported residency and CPU/GPU split when a model is loaded.
- Use **Ctrl+N** for a new chat. Search previous conversations in the sidebar and file related threads in named projects. Pin a project to keep it at the top. Save reusable prompts in **Pinned prompts**. Add a fact in **Memory** or begin a normal message with `Remember that …` or `/remember …` to save it across chats.
- Drop documents into a conversation. SuperAI indexes text from PDFs, Word documents, XLSX workbooks, CSV files, Markdown, JSON, and common source files. Workbook retrieval uses cached cell values when available and keeps the sheet name and row number. Scanned PDFs require OCR before upload.
- Turn on **Web** for a specific send, or enter public URLs to read them. **Deep Research** runs parallel DuckDuckGo searches, with Yahoo and Bing RSS as fallbacks. It reads up to five public pages and assembles a report with numbered source cards. Cards identify results that only have a search excerpt. Search text and requested URLs go to public services. Queries with detected private context or credentials are withheld.
- Generated code opens a read-only preview in the **Workbench** as the reply streams. After the reply finishes, you can edit complete code blocks, copy their source, or export a ZIP. HTML and JavaScript use an isolated browser frame. Use **Run** to activate a preview or execute a supported Python or Windows batch file.
- Turn on **Agent Swarm** for an observable plan and progress from the planner, document retrieval, public web research when requested, the workspace agent, and relevant enabled connections. The plan and activity cards summarize actions and results. The local model can inspect files, edit projects, run scripts, and attempt up to six corrections after an unsuccessful initial run.
- In **Safe Mode**, the agent requests approval for writes and execution. **Autonomous Mode** lets it edit and run scripts inside the workspace. Agent-requested file deletion still asks for approval. A Windows AppContainer and Job Object limit tool filesystem access, networking, memory, process count, output, and execution time. Python scripts use an isolated standard-library runtime.
- Press **STOP** or **Esc** to cancel live inference, stop the agent loop, and terminate a running sandbox process tree. A job has a 30-second ceiling. A connected service can finish an operation it already received before STOP.
- Use the microphone to record and transcribe offline with the bundled setup for English. Stop recording to insert the text into your draft. Speech playback uses an installed Windows or browser-local voice.

## Code intelligence and selection editing

With **Agent** enabled, ask for a repo map or a named symbol in a project under the workspace. The index uses Python AST parsing, available local Tree-sitter grammars, and lightweight language patterns. Results include function, class, import, and route locations where the language supports them.

Highlight text in the Workbench and click **Edit Selection with SuperAI**. Describe the change, then review the local Ollama rewrite and diff. **Accept** replaces the reviewed selection. Saved files are checked for intervening changes, and draft edits stay in the editor until saved.

## Custom agents and MCP tools

Choose **+ Create Custom Agent** to add a local persona, trigger keywords, and allowed tools. There are three starter profiles for code review, executive writing, and troubleshooting. A matching profile guides the chat reply. Turn on **Agent** to let it use its allowed tools.

Open **Connections & Extensions → MCP Servers** for Context7, Chrome DevTools, Sequential Thinking, and the workspace filesystem and Git tools. External packages use pinned versions and are discovered without launching a package during SuperAI startup. Context7 sends the reviewed public query only after approval. Chrome DevTools inspects an isolated workspace HTML preview. Workspace filesystem and Git tools support read-only lookups.

**OSINT & Defensive Audit** handles local domain summaries, one approved public DNS or registration lookup, a provided profile link's format, workspace EXIF and file hashes, Python code hygiene, and unpinned dependencies. It reports remediation and keeps private workspace data local.

**Connections & Extensions → AI Cloud Compute** includes free-key links alongside Google AI Studio and OpenRouter. Existing usable legacy Open WebUI keys are imported into the encrypted vault, where you can confirm free-tier eligibility and enable each connection. **Llama 3.2 3B** is the default local model and the first smaller fallback when a larger selection will not fit.

In **Workbench**, use the headless Aider control to prepare edits for explicitly selected workspace files. Review the diffs before applying. **AI Upgrade Scout** compares public offerings and can apply supported local preset changes with a backup and validation.

In **Settings → Remote Phone Access**, set a PIN or password and enable private Tailscale Serve after this PC has joined your tailnet. The app shows the private address and QR code. Phone sign-in uses a separate secure session, and laptop launch remains automatic.

## Local data and limits

`%LOCALAPPDATA%\SuperAI\superai.db` holds conversations, settings, memory, pins, and document indexes. Generated files live under `%LOCALAPPDATA%\SuperAI\superai_workspace`. These paths keep private data outside the OneDrive project directory. The database relies on Windows user-profile access controls. It is readable by software running with your Windows account. Tool file paths are confined to the workspace, and code execution stops if Windows cannot establish the sandbox.

Ollama keeps downloaded models in its regular model store. The Intel GPU can handle inference when the Ollama Vulkan backend and a compatible Intel driver are present. The CPU works as a fallback. GPU offload and memory use vary with the model and context. Installed Windows or browser updates are controlled separately by those applications.

## Connections and extensions

Press **Ctrl+E** or open **Connections & Extensions** in the sidebar. Select a provider, enter its required fields, and choose **Test & Connect**. Toggle a connection to control whether SuperAI can use its tools in Agent Swarm. An account or feed you connect will receive the requests needed to perform the requested task.

| Connection | Configuration and actions |
| --- | --- |
| Email | Gmail, Yahoo, or Custom IMAP/SMTP with TLS and a supported app password. Outlook and Hotmail require a valid Microsoft OAuth access token for IMAP/SMTP. The app can read recent messages and draft or send mail. |
| GitHub | A personal access token scoped to the relevant repositories. The app can list repositories, read issues, and commit explicitly selected workspace files to a branch and open a pull request. |
| Calendar | A public iCalendar/Google Calendar feed, a Workspace `.ics` file, an authenticated CalDAV calendar URL, or a local schedule. The app can read calendar events and create reminders in a local schedule. |
| Messaging | A Discord or Slack webhook, or a Telegram bot token and chat ID. The agent can propose a notification when a task finishes. |
| Custom REST | One configured HTTPS endpoint, HTTP method, and optional API authentication header. The agent can call that configured operation. |

Sending email, pushing code and opening a pull request, posting a notification, and changing an external service through a custom API always show an **Approve & Execute** card. Inspect the destination and contents before approving. Approvals expire and apply to one prepared action. Safe and Autonomous modes use the same external approval rules.

Slack incoming webhooks and custom write endpoints that lack a read-only test can be saved as **Untested**. A successful approved request changes the connection status to **Connected**.

Connection secrets are encrypted in `%LOCALAPPDATA%\SuperAI\connections.enc`. Windows DPAPI protects the Fernet key in `.superai_secret.key` for the current Windows user on this laptop. Connection details shown by the app omit passwords and tokens. An expired access token can be replaced in the hub. Microsoft documents the Outlook authentication requirement. [Outlook IMAP settings](https://support.microsoft.com/en-us/outlook/settings-for-imap4-access-to-microsoft-personal-email-accounts)

## System and browser agents

Open **Connections & Extensions → System Agents** and enable the tools you want to use. Then turn on **Agent** in the chat composer and name the task.

- **Wi-Fi & Network Doctor** inspects adapters and checks gateway and DNS latency. It can prepare a DNS flush, a Winsock reset, a DHCP release and renew, or a Wi-Fi adapter restart.
- **PC Health & Troubleshooting** reports CPU and memory usage, system disk space, startup entries, and critical Windows events. It can prepare an application close, targeted temp-file cleanup, or a Windows integrity check or repair.
- **File & Downloads Organizer** previews sorting and byte-identical duplicates in Desktop and Downloads. Review the exact source and destination before approving moves. An organizer receipt can prepare a reversal during the session.
- **Chrome Browser Agent** opens a visible dedicated window using `%LOCALAPPDATA%\SuperAI\browser_profile`. Include the full page URL in your request. The agent supports static pages, structured extraction, tab screenshots, and standard text forms on the current HTTPS origin. For a supported sign-in form, type the password in the dedicated window, then ask SuperAI to prepare the form submission for review. Script-driven pages and cross-origin forms require a regular browser.
- **Screen Troubleshooter** gives you three seconds to switch to the window you want to capture. Screenshots are stored in the workspace. Image analysis uses an installed local vision model such as **Moondream 1.8B** in Model Manager.

Windows repairs, file moves and cleanup, form fills, and submissions require a fresh **Approve & Execute** click in Safe and Autonomous modes. The card lists the command, destination or fields, and expected effect. Approvals expire after three minutes. Windows may require administrator access for maintenance commands. Offline Vault keeps the browser agent offline. Tool results are processed by local Ollama.

## Cloud compute and the privacy firewall

Open **Connections & Extensions → AI Cloud Compute & Free GPUs** to configure Groq, Gemini, OpenRouter, Cloudflare Workers AI, or a custom OpenAI-compatible HTTPS endpoint. Enter a free-tier key and confirm the account or endpoint is configured for quota-only usage. Cloudflare also needs your account ID. OpenRouter uses `openrouter/free`. Set a smaller priority number to try that provider earlier.

- **Auto-Smart Cascade** sends eligible public prompts to configured providers in priority order. When Groq has no eligible route, Google AI Studio and OpenRouter move ahead of other cloud providers in both Auto and Turbo. Rate limits, timeout, or incomplete output can trigger the next provider and then Local Ollama. A failed attempt’s partial answer is cleared before the next route starts.
- **Cloud Turbo** prefers the quickest enabled route using observed time to first response. Priority resolves routes without measurements.
- **Offline Vault** keeps chat inference on Ollama and disables outbound web research and connected tools for the chat. Local files, local models, and offline voice stay available.

Agent runs, local documents, saved memory, custom system instructions, private requests, and chats with local or quarantined history are routed to Ollama. The firewall uses the available context and recognizable private markers. Use Offline Vault when pasting sensitive text that may look public. Web excerpts and email bodies are presented as passive data, with tool execution disabled for affected chats. The app masks configured credentials and recognized token formats in chat storage, logs, and tool output.

When a turn reads connected email, calendar records, or passages from an uploaded document, the chat gains a persistent **Private Vault Thread (Local Locked)** badge. **Unlock Cloud Routing** allows eligible new prompts to use configured cloud providers without sending prior chat history, local files, memory, or custom instructions. Another private read restores the lock. For Groq, Google AI Studio, and OpenRouter, **Refresh Models** checks the enabled model options using the saved provider key.

Each provider controls its model availability, quotas, and billing. The built-in presets use documented free routes. Confirm your account settings before enabling a provider, especially for a custom endpoint. [Groq limits](https://console.groq.com/docs/rate-limits) · [Gemini pricing](https://aistudio.google.com/docs/pricing) · [OpenRouter free models](https://openrouter.ai/collections/free-models) · [Cloudflare Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/)

## Verify

In VS Code, run **Tasks: Run Task → Run Full Audit & Tests**. To install the audit tools in a new environment, run `.venv\Scripts\python.exe -m pip install -r requirements-dev.txt` after creating the environment.

```bat
set PYTHONUTF8=1
.venv\Scripts\python.exe test_superai.py
.venv\Scripts\python.exe test_superai.py --live-web
.venv\Scripts\python.exe -m unittest test_connections test_session test_llm_router
```

The default suites run without internet or downloaded Ollama models. They exercise the one-time launch, session rejection, cloud cascade, private-route rules, evidence quarantine, credentials and log redaction, the workspace jail, and native Windows process cancellation. `--live-web` also checks public search and page retrieval. Provider tests use fixtures and mocked transports. Use **Test Connection** to verify a real account.

The optional browser audit uses Microsoft Edge already installed on Windows. It starts SuperAI with temporary local data and fixture responses for Ollama and external providers.

```bat
.venv\Scripts\python.exe test_superai_ui.py
```
