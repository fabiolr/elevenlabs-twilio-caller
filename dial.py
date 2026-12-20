#!/usr/bin/env python3
"""Outbound Caller - outbound call helper (ElevenLabs Conversational AI agents + Twilio).

DRY RUN by default: prints what would be sent and places no call.
Add --go to place ONE real call.

Usage:
  python3 dial.py --to +1XXXXXXXXXX --scenario dentist-assistant
  python3 dial.py --to +1XXXXXXXXXX --scenario dentist-as-me
  python3 dial.py --to +1XXXXXXXXXX --goal "..." [--facts "..."] [--mode assistant|as-me] [--lang English] [--on-behalf-of "Alex Rivera"]
  python3 dial.py --to +1XXXXXXXXXX --mode as-me --caller-id +1YYYYYYYYYY --goal "..."   # show your verified caller ID
  python3 dial.py --status <conversation_id> [--wait 600] [--save transcripts/call.txt]

Caller ID (--caller-id / --from-caller-id):
  Omitted: ElevenLabs POST /v1/convai/twilio/outbound-call places the call from the Twilio number imported
           into ElevenLabs (ELEVENLABS_PHONE_NUMBER_ID).
  Given:   ElevenLabs POST /v1/convai/twilio/register-call (direction=outbound) returns TwiML, then Twilio
           Calls.create(From=<caller id>, To=<to>, Twiml=<TwiML>) places the call showing that caller ID.
           The caller ID must be a Twilio number or a Verified Outgoing Caller ID on the Twilio account.
           register-call needs the agent's audio formats set to ulaw_8000.

Modes:
  assistant (default): calls on behalf of {{on_behalf_of}} as their assistant, with a per-language voice.
  as-me:               speaks in the first person as {{on_behalf_of}}, with your cloned voice
                       (ELEVENLABS_CLONED_VOICE_ID).

--goal is required unless --scenario is given. Configuration and secrets come from environment
variables (or a local .env file, see .env.example) and are never printed.
"""
import argparse, base64, os, json, re, sys, time, urllib.parse, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.elevenlabs.io"


def load_dotenv(path: str = os.path.join(HERE, ".env")) -> None:
    """Tiny .env loader (KEY=VALUE lines, '#' comments). Real environment variables win."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v


load_dotenv()

LANG_CODE_MAP = {
    "english": "en", "en": "en",
    "spanish": "es", "es": "es",
    "portuguese": "pt-br", "pt-br": "pt-br", "pt": "pt-br",
    "french": "fr", "fr": "fr",
    "italian": "it", "it": "it",
    "korean": "ko", "ko": "ko",
    "russian": "ru", "ru": "ru",
    "ukrainian": "uk", "uk": "uk",
    "japanese": "ja", "ja": "ja",
}

# Assistant-mode voices per language. Set them in .env, e.g. ASSISTANT_VOICE_EN=<voice id from the
# ElevenLabs voice library>. If a language has no voice configured, the agent's default voice is used.
ASSISTANT_VOICE_ENV = {
    "en": "ASSISTANT_VOICE_EN",
    "pt-br": "ASSISTANT_VOICE_PT_BR",
    "es": "ASSISTANT_VOICE_ES",
    "fr": "ASSISTANT_VOICE_FR",
    "it": "ASSISTANT_VOICE_IT",
    "ko": "ASSISTANT_VOICE_KO",
    "ru": "ASSISTANT_VOICE_RU",
    "uk": "ASSISTANT_VOICE_UK",
    "ja": "ASSISTANT_VOICE_JA",
}

# Example booking briefs. Personal details belong in OWNER_PROFILE / --profile-file, not here.
SCENARIOS = {
    "dentist-assistant": {
        "mode": "assistant",
        "goal": "Book a dental cleaning and checkup appointment for {{on_behalf_of}} at the dental office you are calling.",
        "facts": (
            "Preferred: a weekday morning next week, ideally Tuesday or Wednesday.\n"
            "Acceptable: any weekday morning or early afternoon next week.\n"
            "Not acceptable: evenings, weekends, or any day this week. Do not agree to those; ask what else is available.\n"
            "The appointment is for a routine cleaning and checkup; there are no specific complaints.\n"
            "If asked whether {{on_behalf_of}} is an existing patient: unknown - say you will check and call back.\n"
            "Before finishing, confirm the date, time, and the name the appointment is under."
        ),
    },
    "dentist-as-me": {
        "mode": "as-me",
        "goal": "Book a dental cleaning and checkup appointment for yourself at the dental office you are calling.",
        "facts": (
            "Preferred: a weekday morning next week, ideally Tuesday or Wednesday.\n"
            "Acceptable: any weekday morning or early afternoon next week.\n"
            "Not acceptable: evenings, weekends, or any day this week. Do not agree to those; ask what else is available.\n"
            "The appointment is for a routine cleaning and checkup; there are no specific complaints.\n"
            "Existing patient status: unknown - if asked, say you will check and call back.\n"
            "Before finishing, confirm the date and time."
        ),
    },
}

E164 = re.compile(r"^\+[1-9]\d{6,14}$")

# Nothing sent to the agent may describe the call as a test: the agent is told it is making a normal call.
BANNED = re.compile(r"\btest(s|ing|ed)?\b", re.IGNORECASE)


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def require_env(name: str) -> str:
    v = env(name)
    if not v or v.upper().startswith("YOUR_"):
        sys.exit(f"{name} is not set (see .env.example)")
    return v


def elevenlabs_key() -> str:
    return require_env("ELEVENLABS_API_KEY")


def profile_text(profile_file: str | None) -> str:
    """Owner profile passed to the agent as {{person_profile}}: --profile-file, else $OWNER_PROFILE."""
    if profile_file:
        with open(profile_file, encoding="utf-8") as f:
            return f.read().strip()
    return env("OWNER_PROFILE").replace("\\n", "\n")


def mask(n: str) -> str:
    return n[:2] + "******" + n[-4:] if n and len(n) > 6 else "***"


def twilio_creds():
    """Return (account_sid, auth_token) from env. Never print these."""
    return require_env("TWILIO_ACCOUNT_SID"), require_env("TWILIO_AUTH_TOKEN")


def api_text(method: str, path: str, key: str, body=None):
    """Like api(), but returns the raw response text (register-call returns TwiML)."""
    req = urllib.request.Request(API + path, method=method,
                                 headers={"xi-api-key": key, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:1000]


def twilio_create_call(sid: str, token: str, from_number: str, to_number: str, twiml: str):
    data = urllib.parse.urlencode({"From": from_number, "To": to_number, "Twiml": twiml}).encode()
    auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
    req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", data=data,
                                 method="POST", headers={"Authorization": "Basic " + auth,
                                                         "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:1000]


def api(method: str, path: str, key: str, body=None):
    req = urllib.request.Request(API + path, method=method,
                                 headers={"xi-api-key": key, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:1000]


def show_conversation(key: str, conv_id: str, wait: int, save: str | None = None):
    deadline = time.time() + wait
    while True:
        st, c = api("GET", f"/v1/convai/conversations/{conv_id}", key)
        if st != 200:
            print("conversation HTTP", st, c); return
        status = c.get("status")
        if status in ("done", "failed") or time.time() >= deadline:
            break
        time.sleep(5)
    lines = []

    def out(s: str = ""):
        print(s)
        lines.append(s)

    meta = c.get("metadata") or {}
    out(f"conversation: {conv_id}")
    out(f"status: {status} | duration_s: {meta.get('call_duration_secs')} "
        f"| start_unix: {meta.get('start_time_unix_secs')} | termination: {meta.get('termination_reason')}")
    init = (c.get("conversation_initiation_client_data") or {})
    dv = init.get("dynamic_variables") or {}
    if dv:
        out(f"call_mode: {dv.get('call_mode')} | goal: {dv.get('goal')}")
    out("--- transcript (time_in_call_s | role | message | interrupted) ---")
    for t in c.get("transcript") or []:
        tic = t.get("time_in_call_secs")
        msg = t.get("message")
        tools = [tc.get("tool_name") for tc in (t.get("tool_calls") or [])]
        line = f"{tic} | {t.get('role')} | {msg}"
        if t.get("interrupted"):
            line += " | interrupted"
        if tools:
            line += f" | tools={tools}"
        m = t.get("conversation_turn_metrics") or {}
        if m:
            metrics = (m.get("metrics") or {})
            line += " | metrics=" + json.dumps({k: round(v.get("elapsed_time", 0), 3) for k, v in metrics.items()})
        out(line)
    analysis = c.get("analysis") or {}
    out("--- analysis ---")
    out(f"call_successful: {analysis.get('call_successful')}")
    out(f"summary: {analysis.get('transcript_summary')}")
    dc = analysis.get("data_collection_results") or {}
    out("data_collection: " + json.dumps({k: v.get("value") for k, v in dc.items()}, ensure_ascii=False))
    if save:
        d = os.path.dirname(save)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(save, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print("saved transcript to", save)


def check_payload(body: dict):
    """Refuse to send anything to the agent that calls this a test."""
    dv = body["conversation_initiation_client_data"]["dynamic_variables"]
    problems = []
    for k in ("goal", "facts", "call_mode", "on_behalf_of", "language", "person_profile"):
        if BANNED.search(str(dv.get(k, ""))):
            problems.append(f"dynamic variable '{k}' contains banned wording")
    if problems:
        sys.exit("Refusing: " + "; ".join(problems))


def main():
    p = argparse.ArgumentParser(description="Place outbound phone calls with an ElevenLabs Conversational AI agent "
                                            "over Twilio. Dry run unless --go is given.")
    p.add_argument("--to", help="Destination E.164 number")
    p.add_argument("--scenario", choices=sorted(SCENARIOS), help="Preset brief (sets goal, facts and default mode)")
    p.add_argument("--goal", default=None, help="Goal of the call (required unless --scenario is given)")
    p.add_argument("--facts", default=None, help="Facts and constraints for the call")
    p.add_argument("--mode", choices=["assistant", "as-me"], default=None,
                   help="assistant (default): call as the assistant of --on-behalf-of; as-me: speak as --on-behalf-of")
    p.add_argument("--llm", default=None, help="Optional per-call LLM override (must be enabled for overrides on the agent)")
    p.add_argument("--lang", "--language", dest="language", default="English", help="Language of the call (default: English)")
    p.add_argument("--on-behalf-of", default=None, help="Name the agent calls for (default: $OWNER_NAME)")
    p.add_argument("--profile-file", default=None, help="Text file with the owner profile (default: $OWNER_PROFILE)")
    p.add_argument("--voice-id", default=None, help="Optional per-call voice override")
    p.add_argument("--go", action="store_true", help="Actually place the call (default is a dry run)")
    p.add_argument("--caller-id", "--from-caller-id", dest="caller_id", nargs="?", const="", default=None,
                   help="Show this E.164 caller ID (Twilio number or verified outgoing caller ID) via register-call. "
                        "Bare --caller-id uses $TWILIO_CALLER_ID.")
    p.add_argument("--target", default=None,
                   help="Optional mid-call ask_owner target label, passed as dynamic variable target_id "
                        "(default: $CALLER_RELAY_TARGET)")
    p.add_argument("--status", help="Fetch transcript/timing for a conversation id")
    p.add_argument("--wait", type=int, default=0, help="Seconds to wait for the conversation to finish (with --status)")
    p.add_argument("--save", default=None, help="Save the transcript output to this file (with --status)")
    a = p.parse_args()

    if a.status:
        show_conversation(elevenlabs_key(), a.status, a.wait, a.save); return
    if not a.to or not a.to.startswith("+"):
        sys.exit("--to +E.164 is required")
    if not E164.match(a.to):
        sys.exit("--to must be E.164, e.g. +15555550102")
    if a.caller_id == "":
        a.caller_id = env("TWILIO_CALLER_ID")
        if not a.caller_id:
            sys.exit("--caller-id given without a number and TWILIO_CALLER_ID is not set")
    if a.caller_id:
        if not E164.match(a.caller_id):
            sys.exit("--caller-id must be E.164, e.g. +15555550101")
        if a.caller_id == a.to:
            sys.exit("Refusing: --caller-id equals --to. Twilio rejects calls where From and To are the same number; "
                     "use a different destination or omit --caller-id.")

    on_behalf_of = a.on_behalf_of or env("OWNER_NAME")
    if not on_behalf_of:
        sys.exit("--on-behalf-of or OWNER_NAME is required")

    sc = SCENARIOS.get(a.scenario) if a.scenario else {}
    goal = a.goal if a.goal is not None else sc.get("goal")
    facts = a.facts if a.facts is not None else sc.get("facts", "")
    mode = a.mode or sc.get("mode") or "assistant"
    if not goal or not goal.strip():
        sys.exit("--goal is required (or use --scenario)")
    goal = goal.replace("{{on_behalf_of}}", on_behalf_of)
    facts = facts.replace("{{on_behalf_of}}", on_behalf_of)

    lang_code = LANG_CODE_MAP.get(a.language.strip().lower(), a.language.strip().lower())
    override = {"agent": {"language": lang_code}}
    if a.llm:
        override["agent"]["prompt"] = {"llm": a.llm}
    if a.voice_id:
        voice_id = a.voice_id
    elif mode == "as-me":
        voice_id = env("ELEVENLABS_CLONED_VOICE_ID")
        if not voice_id:
            print("Note: ELEVENLABS_CLONED_VOICE_ID is not set; the agent's default voice will be used for as-me mode.",
                  file=sys.stderr)
    else:
        voice_id = env(ASSISTANT_VOICE_ENV.get(lang_code, "")) if lang_code in ASSISTANT_VOICE_ENV else ""
    if voice_id:
        override["tts"] = {"voice_id": voice_id}

    agent_id = env("ELEVENLABS_AGENT_ID") or "YOUR_AGENT_ID"
    dvs = {
        "on_behalf_of": on_behalf_of,
        "today_date": time.strftime("%A, %B %d, %Y"),
        "call_mode": mode,
        "goal": goal,
        "person_profile": profile_text(a.profile_file),
        "facts": facts,
        "language": a.language,
    }
    target = a.target or env("CALLER_RELAY_TARGET")
    if target:
        dvs["target_id"] = target
    body = {
        "agent_id": agent_id,
        "agent_phone_number_id": env("ELEVENLABS_PHONE_NUMBER_ID") or "YOUR_PHONE_NUMBER_ID",
        "to_number": a.to,
        "conversation_initiation_client_data": {
            "dynamic_variables": dvs,
            "conversation_config_override": override,
        },
        # Twilio answering-machine detection intentionally omitted (disabled).
    }
    check_payload(body)
    if a.caller_id:
        return dial_with_caller_id(a, body, mode)
    if not a.go:
        safe = json.loads(json.dumps(body))
        prof = safe["conversation_initiation_client_data"]["dynamic_variables"]["person_profile"]
        safe["conversation_initiation_client_data"]["dynamic_variables"]["person_profile"] = f"<{len(prof)} chars of profile>"
        safe["to_number"] = mask(a.to)
        print("DRY RUN - no call placed. Route: ElevenLabs outbound-call | Mode:", mode,
              "| scenario:", a.scenario or "-", "| llm override:", a.llm or "(agent default)")
        print("POST", API + "/v1/convai/twilio/outbound-call")
        print(json.dumps(safe, indent=2, ensure_ascii=False))
        print("Payload check: OK (no banned wording, no secrets printed)")
        return
    key = elevenlabs_key()
    require_env("ELEVENLABS_AGENT_ID")
    require_env("ELEVENLABS_PHONE_NUMBER_ID")
    st, r = api("POST", "/v1/convai/twilio/outbound-call", key, body)
    print("outbound-call HTTP", st)
    print(json.dumps(r) if not isinstance(r, str) else r)


def dial_with_caller_id(a, body: dict, mode: str):
    """register-call route: ElevenLabs returns TwiML, Twilio places the call with the chosen caller ID."""
    reg = {
        "agent_id": body["agent_id"],
        "from_number": a.caller_id,
        "to_number": a.to,
        "direction": "outbound",
        "conversation_initiation_client_data": body["conversation_initiation_client_data"],
    }
    if not a.go:
        safe = json.loads(json.dumps(reg))
        dv = safe["conversation_initiation_client_data"]["dynamic_variables"]
        dv["person_profile"] = f"<{len(dv['person_profile'])} chars of profile>"
        safe["from_number"], safe["to_number"] = mask(a.caller_id), mask(a.to)
        print("DRY RUN - no call placed. Route: register-call + Twilio Calls.create | Mode:", mode,
              "| scenario:", a.scenario or "-", "| llm override:", a.llm or "(agent default)")
        print("Step 1: POST", API + "/v1/convai/twilio/register-call")
        print(json.dumps(safe, indent=2, ensure_ascii=False))
        print("Step 2: POST https://api.twilio.com/2010-04-01/Accounts/<TWILIO_ACCOUNT_SID>/Calls.json")
        print(json.dumps({"From": mask(a.caller_id), "To": mask(a.to),
                          "Twiml": "<TwiML returned by step 1>"}, indent=2))
        print("Payload check: OK (no banned wording, no secrets printed)")
        print("Note: register-call requires the agent audio formats to be ulaw_8000 (inbound and outbound).")
        return
    key = elevenlabs_key()
    require_env("ELEVENLABS_AGENT_ID")
    sid, token = twilio_creds()
    st, twiml = api_text("POST", "/v1/convai/twilio/register-call", key, reg)
    if st != 200 or "<Response" not in twiml:
        print("register-call HTTP", st)
        print(twiml[:500] if "<" not in twiml else "<unexpected non-TwiML response>")
        sys.exit("register-call failed; no Twilio call placed")
    st, r = twilio_create_call(sid, token, a.caller_id, a.to, twiml)
    print("twilio Calls.create HTTP", st)
    if isinstance(r, dict):
        print(json.dumps({k: r.get(k) for k in ("sid", "status", "direction")}))
    else:
        print(r)


if __name__ == "__main__":
    main()
