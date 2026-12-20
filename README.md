# elevenlabs-twilio-caller

Outbound AI phone caller built on **ElevenLabs Conversational AI** agents and **Twilio**. It places real phone calls that book appointments, ask questions, navigate phone menus, and handle verification, in many languages, either as your assistant or in your own cloned voice. An optional mid-call relay lets you answer questions the agent can't (for example a one-time code) while the other party is on hold.

`dial.py` is a **dry run by default**: it prints the request it would send and places no call. Add `--go` to dial.

## Architecture

```
                 +---------------------------+        +------------------+
  dial.py  ----> | ElevenLabs Conversational | <----> | Twilio (outbound | ----> phone network
  (dry run /     | AI agent (agent_prompt)   |        | number / verified|
   --go)         +-------------+-------------+        | Caller ID)       |
                               | ask_owner / check_owner_reply (webhook tools, optional)
                               v
                     +-------------------+   GET /v1/pending, POST /v1/reply   +----------------+
                     | relay/server.py   | <--------------------------------- | you / assistant |
                     | (mid-call relay)  | ---- optional OWNER_WEBHOOK -----> | reply_cli.py    |
                     +-------------------+                                    +----------------+
```

- **Voice agent.** An ElevenLabs Conversational AI agent runs the call. Recommended settings: TTS model `eleven_v3_conversational`, speech-to-text `scribe_v3_live`, and audio format `ulaw_8000` for input and output (required by the `register-call` route). The agent's system prompt is [`agent_prompt.txt`](agent_prompt.txt); per-call details are passed as dynamic variables (`on_behalf_of`, `call_mode`, `goal`, `facts`, `person_profile`, `language`, `today_date`).
- **Default route.** `POST /v1/convai/twilio/outbound-call` asks ElevenLabs to place the call from the Twilio number imported into ElevenLabs (`ELEVENLABS_PHONE_NUMBER_ID`).
- **Verified Caller ID route (`--caller-id`).** `POST /v1/convai/twilio/register-call` (direction `outbound`) returns TwiML, then Twilio `Calls.create(From=<caller id>, To=<destination>, Twiml=<TwiML>)` places the call showing that caller ID. The caller ID must be a Twilio number or a **Verified Outgoing Caller ID** on your Twilio account, e.g. your personal mobile.
- **Mid-call relay (optional).** [`relay/`](relay/) is a small stdlib HTTP server. When the other party asks for something the agent doesn't have (an OTP code, an account detail, a decision), the agent calls the `ask_owner` webhook tool, asks them to hold, and the relay stores the question and long-polls (about 22 s) for an answer. The owner answers with `POST /v1/reply` or `relay/reply_cli.py`. If no answer arrives in time, `ask_owner` returns `pending` and the agent keeps polling with `check_owner_reply`; after about 4 minutes the request expires and the agent says it will call back.

## Two modes

| Mode | Who the agent is | Voice |
|---|---|---|
| `--mode assistant` (default) | The personal assistant of `--on-behalf-of` / `OWNER_NAME`, calling on their behalf | Per-language voice from `ASSISTANT_VOICE_<LANG>` |
| `--mode as-me` | The person themselves, speaking in the first person | Your cloned voice, `ELEVENLABS_CLONED_VOICE_ID` |

Combine `--mode as-me` with `--caller-id` to have the call show your own verified number.

## Setup

### 1. ElevenLabs agent
The fastest path is [`agent_config.example.json`](agent_config.example.json), the working agent configuration (models, audio formats, tools, overrides and prompt). [`SKILL.md`](SKILL.md) is a step-by-step playbook an AI agent can follow to recreate and operate the whole setup. To configure it by hand:

1. Create a Conversational AI agent in ElevenLabs.
2. Paste [`agent_prompt.txt`](agent_prompt.txt) as the agent's system prompt.
3. Set the TTS model to `eleven_v3_conversational` and speech-to-text to `scribe_v3_live`.
4. Set input and output audio formats to `ulaw_8000` (needed for `--caller-id`).
5. Enable the system tools the prompt relies on: `end_call`, `skip_turn`, `play_keypad_touch_tone` (DTMF) and `voicemail_detection`.
6. In the agent's **Security** settings, allow overrides for the fields `dial.py` sends per call: agent language, TTS voice, and prompt LLM (only if you use `--llm`). Add the dynamic variables listed above.
7. Optional: create a professional voice clone of your own voice for `--mode as-me`.

### 2. Twilio number
1. Buy a Twilio phone number (or use an existing one).
2. Import it into ElevenLabs (Conversational AI -> Phone numbers -> import from Twilio, using your Twilio Account SID and Auth Token). Note the ElevenLabs phone number id (`phnum_...`).
3. **Optional verified Caller ID:** in the Twilio console, verify your personal phone number as a **Verified Caller ID** (Twilio calls it and asks for a code). Then `--caller-id <your number>` makes outbound calls show that number.

### 3. International calls
Twilio blocks calls to most countries by default. Enable the destination countries under **Twilio Console -> Voice -> Settings -> Geo permissions** before calling abroad. International calls are billed at Twilio's per-country rates.

### 4. Configure
```bash
git clone https://github.com/<owner>/elevenlabs-twilio-caller.git
cd elevenlabs-twilio-caller
cp .env.example .env      # then fill in your values
```
`dial.py` and the relay use only the Python standard library (Python 3.10+). `.env` is loaded automatically if present; real environment variables take precedence. See [`.env.example`](.env.example) for every variable.

### 5. Optional: deploy the mid-call relay
1. Run the relay behind HTTPS (ElevenLabs calls it from the internet), e.g. with a reverse proxy:
   ```bash
   set -a; . ./.env; set +a
   python3 relay/server.py          # listens on CALLER_RELAY_HOST:CALLER_RELAY_PORT (default 127.0.0.1:8791)
   curl -s https://relay.example.com/health    # {"ok": true}
   ```
2. In ElevenLabs, store `CALLER_RELAY_SECRET` as a workspace secret. Fill `<RELAY_HOST>` and `<ELEVENLABS_SECRET_ID>` in [`relay/elevenlabs_tools.json`](relay/elevenlabs_tools.json), then register both tools (`POST /v1/convai/tools` with `{"tool_config": ...}`) and attach them to the agent. If you use `target_id`, add it as a dynamic variable on the agent.
3. To be notified of new questions, set `OWNER_WEBHOOK_MODE=webhook` and `OWNER_WEBHOOK_URL` (optionally `OWNER_WEBHOOK_SECRET`). Otherwise poll `python3 relay/reply_cli.py --list`.
4. Answer a question:
   ```bash
   python3 relay/reply_cli.py --list
   python3 relay/reply_cli.py --request-id rq_xxx --answer "123456"
   ```

Run the relay tests with `pip install -r requirements.txt && python3 -m pytest -q relay/test_relay.py`.

## Usage

```bash
# Dry run (default): shows the request, places no call
python3 dial.py --to +15555550102 --scenario dentist-assistant

# Place the call as the assistant, in English
python3 dial.py --to +15555550102 --mode assistant \
  --goal "Book a dental cleaning for {{on_behalf_of}} next week." \
  --facts "Weekday mornings only." --go

# Call as yourself, in your cloned voice, showing your verified caller ID
python3 dial.py --to +15555550102 --mode as-me --caller-id +15555550101 \
  --goal "Ask about the status of my order." --go
# Bare --caller-id uses TWILIO_CALLER_ID from .env
python3 dial.py --to +15555550102 --mode as-me --caller-id --goal "Ask about opening hours." --go

# Another language (voice from ASSISTANT_VOICE_ES in assistant mode)
python3 dial.py --to +15555550102 --lang Spanish --goal "Preguntar el horario de atención." --go

# Custom goal, e.g. closing a credit card
python3 dial.py --to +15555550102 --mode as-me \
  --goal "Close my rewards card ending in 1234." \
  --facts "Decline any retention offers." --go

# After the call: transcript, timing and summary (optionally saved to a file)
python3 dial.py --status <conversation_id> --wait 600 --save transcripts/call.txt
```

Other options: `--on-behalf-of`, `--profile-file` (or `OWNER_PROFILE`), `--voice-id`, `--llm`, `--target`. Run `python3 dial.py --help`.

Safety checks: phone numbers must be E.164; `--caller-id` may not equal `--to`; and `dial.py` refuses to send a goal, facts or profile that describes the call as a "test", because the agent is briefed to make a normal call. Dry runs mask phone numbers and never print secrets.

## Responsible use
Follow the laws that apply to you and to the person you call, including rules on call recording, automated calls, consent, and disclosing that a caller is an AI where required. Only clone and use your own voice, and only show caller IDs you own or are authorized to use.

## License
[MIT](LICENSE)
