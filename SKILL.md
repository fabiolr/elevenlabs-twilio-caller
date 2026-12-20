---
name: elevenlabs-twilio-caller
description: >-
  Replicate and operate an outbound AI phone caller built on ElevenLabs
  Conversational AI and Twilio: set up the agent, link Twilio, optionally deploy
  the mid-call relay, and place calls safely (assistant mode by default, as-me
  only on explicit request, dry run before --go).
---
# ElevenLabs + Twilio Outbound Caller

Use this playbook to (1) recreate the caller from this repository and (2) place outbound calls with it.

## What the user must provide (human-only prerequisites)
An agent cannot create these accounts or verify a phone number on its own. Ask the user for:
1. **ElevenLabs**: an account and an API key with Conversational AI access (`ELEVENLABS_API_KEY`). Optional: an Instant or Professional Voice Clone of the user's **own** voice, for `--mode as-me` (`ELEVENLABS_CLONED_VOICE_ID`).
2. **Twilio**: an account (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`) and a Twilio phone number imported into ElevenLabs (`ELEVENLABS_PHONE_NUMBER_ID`).
3. **Optional Verified Caller ID**: the user's own phone number, verified in the Twilio console as a Verified Caller ID (`TWILIO_CALLER_ID`). Twilio calls that number and asks for a code, so the user must answer.
4. **International calls**: destination countries enabled under Twilio Console -> Voice -> Settings -> Geo permissions.
5. **Optional mid-call relay**: a public HTTPS endpoint that reaches `relay/server.py` (a host plus a reverse proxy or tunnel), and a generated `CALLER_RELAY_SECRET`.

Store secrets in environment variables or a git-ignored `.env` file (see `.env.example`). Never print, log, or commit them.

## 1. Recreate the setup

### 1.1 Get the code
```bash
git clone https://github.com/<owner>/elevenlabs-twilio-caller.git
cd elevenlabs-twilio-caller
cp .env.example .env    # fill in the values the user provided
```

### 1.2 Create the ElevenLabs agent
`agent_config.example.json` is the working agent configuration: TTS `eleven_v3_conversational`, ASR `scribe_v3_live`, `ulaw_8000` input and output audio, system tools `end_call`, `language_detection`, `skip_turn`, `play_keypad_touch_tone` and `voicemail_detection`, the optional `ask_owner` / `check_owner_reply` webhook tools, and overrides enabled for `voice_id`, prompt, LLM, `language` and `first_message`. Its prompt is the same as `agent_prompt.txt`.

1. Edit `agent_config.example.json`: set `conversation_config.tts.voice_id` (`<YOUR_DEFAULT_VOICE_ID>`) to a voice from the user's ElevenLabs voice library, and adjust the dynamic-variable placeholders if you like.
2. If you will **not** use the mid-call relay, remove the `ask_owner` and `check_owner_reply` entries from `conversation_config.agent.prompt.tools` and leave `tool_ids` empty. If you will, do step 1.4 first and put the two returned tool ids in `tool_ids` (or attach them after creation).
3. Create the agent:
   ```bash
   python3 - <<'PY'
   import json, os, urllib.request
   body = json.load(open("agent_config.example.json"))
   body.pop("_comment", None)
   req = urllib.request.Request("https://api.elevenlabs.io/v1/convai/agents/create", method="POST",
       data=json.dumps(body).encode(),
       headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"], "Content-Type": "application/json"})
   print(json.load(urllib.request.urlopen(req)))   # contains the new agent_id
   PY
   ```
   If the API rejects fields, create a blank agent in the ElevenLabs dashboard and apply the same settings there (prompt from `agent_prompt.txt`, models, audio formats, tools, and Security -> overrides).
4. Put the returned agent id in `.env` as `ELEVENLABS_AGENT_ID`.
5. Read the agent back (`GET /v1/convai/agents/<agent_id>`) and check the models, audio formats, tools and overrides match `agent_config.example.json`.

### 1.3 Link Twilio
1. In ElevenLabs (Conversational AI -> Phone numbers), import the user's Twilio number with the Twilio Account SID and Auth Token.
2. Put the ElevenLabs phone number id (`phnum_...`) in `.env` as `ELEVENLABS_PHONE_NUMBER_ID`.
3. Optional verified Caller ID: the user verifies their own number in the Twilio console; put it in `.env` as `TWILIO_CALLER_ID`.
4. Optional international calls: the user enables the destination countries in Twilio Geo permissions.

### 1.4 Optional: mid-call relay
1. Generate a secret: `python3 -c 'import secrets;print(secrets.token_urlsafe(32))'` -> `CALLER_RELAY_SECRET`.
2. Run `relay/server.py` on a host and expose it over public HTTPS (reverse proxy or tunnel). Check `curl -s https://<RELAY_HOST>/health` returns `{"ok": true}` and that `/v1/pending` without the secret returns 401.
3. In ElevenLabs, save `CALLER_RELAY_SECRET` as a workspace secret. In `relay/elevenlabs_tools.json`, replace `<RELAY_HOST>` and `<ELEVENLABS_SECRET_ID>`, then register both tools (`POST /v1/convai/tools` with `{"tool_config": ...}`) and attach them to the agent.
4. Optional: set `OWNER_WEBHOOK_MODE=webhook` and `OWNER_WEBHOOK_URL` so new questions are pushed to the user or their assistant. Otherwise list them with `python3 relay/reply_cli.py --list`.
5. Run the tests: `pip install -r requirements.txt && python3 -m pytest -q relay/test_relay.py`.

## 2. Place calls safely

Rules:
1. **Dry run first.** `dial.py` is a dry run unless `--go` is given. Show the dry run, and pass `--go` only when the user explicitly asked to place that call.
2. **Default to `--mode assistant`.** The agent calls as the assistant of `--on-behalf-of` / `OWNER_NAME`, with the per-language voice from `ASSISTANT_VOICE_<LANG>`.
3. **`--mode as-me` only on explicit request.** It speaks in the first person with the user's cloned voice. Use it only when the user explicitly asks to call as themselves. When calling as the user, also pass `--caller-id` (their verified number) if they have one.
4. **Never call it a "test".** Never put the word "test" in `--goal`, `--facts` or the profile. Always write a real, concrete brief; `dial.py` refuses payloads containing "test".
5. **Never print secrets.**
6. **Follow the law.** Respect rules on recording, automated calls, consent and AI disclosure that apply to the user and the person called.

```bash
# 1) dry run
python3 dial.py --to "+15555550102" --mode assistant \
  --goal "Concrete goal of the call and what to confirm before hanging up." \
  --facts "Verified facts, constraints, and instructions."

# 2) place it (only after the user asked for this call)
python3 dial.py --to "+15555550102" --mode assistant \
  --goal "Concrete goal of the call and what to confirm before hanging up." \
  --facts "Verified facts, constraints, and instructions." --go

# call as the user, in their cloned voice, showing their verified caller ID (explicit request only)
python3 dial.py --to "+15555550102" --mode as-me --caller-id --goal "..." --facts "..." --go

# another language
python3 dial.py --to "+15555550102" --lang Spanish --goal "..." --go
```

Options: `--lang` (name or code: English/en, Portuguese/pt-br, Spanish/es, French/fr, Italian/it, Korean/ko, Russian/ru, Ukrainian/uk, Japanese/ja, ...), `--on-behalf-of`, `--profile-file`, `--voice-id`, `--llm`, `--target`. `--to` and `--caller-id` must be different numbers.

## 3. Mid-call questions
If the other party asks for an OTP, a detail not in the brief, or a decision, the agent asks them to hold and calls `ask_owner`. Answer it:
```bash
python3 relay/reply_cli.py --list
python3 relay/reply_cli.py --request-id <request_id> --answer "<answer>"
```
Only answer with information the user has approved sharing.

## 4. Get the result
- Default route: `dial.py --go` returns a `conversation_id`. Then:
  ```bash
  python3 dial.py --status <conversation_id> --wait 600 --save transcripts/call.txt
  ```
- `--caller-id` route: `dial.py --go` returns a Twilio Call SID. Check the call status in Twilio, then find the matching conversation with `GET /v1/convai/conversations?agent_id=<ELEVENLABS_AGENT_ID>` and read it with `--status <conversation_id>`.
- Report the verified outcome and the exact answers obtained to the user. Do not guess outcomes that the transcript does not show.
